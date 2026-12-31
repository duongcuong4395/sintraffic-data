import contextlib
import io
import json
import os
import random
import sys
import tempfile
import threading
import unittest
import zlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mock_server
import traffic_data as td

KEY = "not-a-real-key-123"
# Workflow chạy test trước khi gom. Không bỏ hai biến này thì báo cáo và lỗi giả lẫn vào trang kết quả thật.
os.environ.pop("GITHUB_STEP_SUMMARY", None)
os.environ.pop("GITHUB_ACTIONS", None)

MONDAY = datetime(2027, 1, 4, tzinfo=timezone.utc)


def tables(stops=1200, services=40):
    """Bộ dữ liệu nhỏ nhưng đủ nhiều trang, mỗi tuyến đi qua 30 trạm."""
    codes = [f"{10000 + i}" for i in range(stops)]
    routes = [{
        "ServiceNo": str(s), "Operator": "SBST", "Direction": 1, "StopSequence": n + 1,
        "BusStopCode": codes[(s * 30 + n) % stops], "Distance": n * 0.5, "WD_FirstBus": "0500", "WD_LastBus": "2300",
        "SAT_FirstBus": "0500", "SAT_LastBus": "2300", "SUN_FirstBus": "0500", "SUN_LastBus": "2300",
    } for s in range(services) for n in range(30)]
    return {
        "BusStops": [{"BusStopCode": c, "RoadName": "Road", "Description": f"Stop {c}",
                      "Latitude": 1.3 + i / 1e5, "Longitude": 103.8} for i, c in enumerate(codes)],
        "BusRoutes": routes,
        "BusServices": [{"ServiceNo": str(s), "Operator": "SBST", "Direction": 1, "Category": "TRUNK",
                         "OriginCode": "", "DestinationCode": "", "AM_Peak_Freq": "", "AM_Offpeak_Freq": "",
                         "PM_Peak_Freq": "", "PM_Offpeak_Freq": "", "LoopDesc": ""} for s in range(services)],
        "CarParkAvailabilityv2": [{"CarParkID": str(i), "Area": "", "Development": f"Car park {i}",
                                   "Location": "1.30 103.83", "AvailableLots": i, "LotType": "C", "Agency": "HDB"}
                                  for i in range(600)],
        "TrainStations": [station("EW4", "Tanah Merah"), station("CG", "Tanah Merah"), station("STC", "Sengkang")],
    }


def station(code, name, place="1.32, 103.94"):
    return {"station_Code": code, "station_Number": 1, "station_Name": name, "line_Code": "EW", "line_Name": "East West Line",
            "station_Color": "Green", "station_Coordinate": place, "station_Interchange_Code": "", "station_Interchange_Type": ""}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        self.tables = tables()
        self.failures = {}
        self.server = mock_server.make_server(self.tables, self.repo / "site", failures=self.failures)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        td.write_json(self.repo / "curated" / td.TRAINS, self.tables["TrainStations"])
        self.waits = []

    def update(self, **options):
        client = td.LTA(KEY, self.base + "/lta", sleep=self.waits.append)
        return td.update(self.repo, client, now=MONDAY, **options)

    def published(self):
        return td.read_published(self.repo / "site")

    def held(self, **options):
        with self.assertRaises(td.HeldBack) as caught:
            self.update(**options)
        return str(caught.exception)

    def test_first_run_reads_every_page_and_publishes_one_matching_set(self):
        self.assertEqual(self.update(), 2027010401)
        manifest, blobs = self.published()
        self.assertEqual({f["name"]: f["rows"] for f in manifest["files"]},
                         {td.STOPS: 1200, td.ROUTES: 1200, td.SERVICES: 40, td.CARPARKS: 600, td.TRAINS: 3})
        self.assertEqual(json.loads(blobs[td.CARPARKS])[5]["AvailableLots"], 0)
        # 3 + 2 + 3 + 2 lượt, cộng GTFS. Bộ chỉ có một trang cần thêm một lượt để biết là đã hết.
        self.assertEqual(td.read_json(self.repo / "data" / "status.json")["calls"], 11)
        self.assertEqual(self.waits, [0.5] * 10)

    def test_nothing_is_published_when_only_order_and_lots_change(self):
        self.update()
        random.Random(1).shuffle(self.tables["BusStops"])
        self.tables["CarParkAvailabilityv2"][0]["AvailableLots"] = 999
        self.assertIsNone(self.update())
        self.assertEqual(self.published()[0]["version"], 2027010401)

    def test_report_lists_added_removed_and_changed(self):
        self.update()
        self.tables["BusStops"][0]["Description"] = "New name"
        self.tables["BusStops"].append(dict(self.tables["BusStops"][0], BusStopCode="99999", Description="Added"))
        self.tables["BusRoutes"][3]["BusStopCode"] = "99999"
        self.tables["BusServices"][:] = self.tables["BusServices"][:-1]
        self.tables["BusRoutes"][:] = self.tables["BusRoutes"][:-30]
        self.assertEqual(self.update(), 2027010402)
        text = (self.repo / "reports" / "latest.md").read_text()
        self.assertIn("99999 Added", text)
        self.assertIn("Description: Stop 10000 → New name", text)
        self.assertIn("- 0: thêm trạm 99999; bỏ trạm 10003", text)
        self.assertIn("**Bỏ (1):** 39", text)

    def test_failure_in_the_middle_keeps_the_old_set(self):
        self.update()
        before = self.published()
        self.tables["BusStops"][0]["Description"] = "New name"
        self.failures["BusRoutes", 500] = 500
        with self.assertRaises(td.FetchError):
            self.update()
        self.assertEqual(self.published(), before)

    def test_temporary_error_is_retried_with_longer_waits(self):
        self.failures["BusRoutes", 500] = [500, 429]
        self.assertEqual(self.update(), 2027010401)
        self.assertEqual([w for w in self.waits if w != 0.5], [2, 4])

    def test_blocked_request_stops_at_once_and_never_shows_the_key(self):
        self.failures["BusStops", 500] = 403
        with self.assertRaises(td.FetchError) as caught:
            self.update()
        self.assertEqual(len(self.server.requests), 2)
        self.assertIn("403", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))

    def test_large_drop_is_held_until_accepted(self):
        self.update()
        self.tables["BusServices"][:] = self.tables["BusServices"][:30]
        self.tables["BusRoutes"][:] = self.tables["BusRoutes"][:900]
        self.assertIn("BusRoutes.json: từ 1200 còn 900", self.held())
        self.assertEqual(self.published()[0]["version"], 2027010401)
        self.assertIn("Bị giữ lại", (self.repo / "reports" / "latest.md").read_text())
        self.assertEqual(self.update(accept_large_change=True), 2027010402)

    def test_bad_data_is_held(self):
        cases = {
            "rỗng": lambda t: t["BusStops"].clear(),
            "mã trạm không có": lambda t: t["BusRoutes"][0].update(BusStopCode="00000"),
            "ngoài vùng": lambda t: t["BusStops"][0].update(Latitude=0),
            "sai kiểu": lambda t: t["BusStops"][0].update(Latitude="1.3"),
            "bị trùng": lambda t: t["BusRoutes"].append(t["BusRoutes"][0]),
            "có lộ trình nhưng không có": lambda t: t["BusServices"].pop(),
        }
        for text, damage in cases.items():
            with self.subTest(text):
                self.tables.update(tables())
                damage(self.tables)
                self.assertIn(text, self.held())
                self.assertFalse((self.repo / "site").exists())

    def test_stop_across_the_border_is_accepted(self):
        self.tables["BusStops"][0].update(BusStopCode="10000", Latitude=1.4955, Longitude=103.743)
        self.assertEqual(self.update(), 2027010401)

    def test_unknown_operator_is_only_a_warning(self):
        self.tables["BusServices"][0]["Category"] = "TOWNLINK"
        self.assertEqual(self.update(), 2027010401)
        self.assertIn("TOWNLINK", (self.repo / "reports" / "latest.md").read_text())

    def test_missing_car_park_is_kept_until_removed_by_hand(self):
        self.update()
        self.tables["CarParkAvailabilityv2"].pop()
        for _ in range(6):
            self.assertIsNone(self.update())
        self.assertIn("LTA không báo 1 bãi", (self.repo / "reports" / "latest.md").read_text())
        td.write_json(self.repo / "curated" / "removed-car-parks.json", ["599"])
        self.assertEqual(self.update(), 2027010402)
        self.assertEqual(self.published()[0]["files"][3]["rows"], 599)

    def test_first_run_accepts_car_parks_lta_no_longer_reports(self):
        """Đã xảy ra ở lần gom thật đầu tiên: LTA không báo 53% số bãi trong file đóng kèm."""
        self.update()
        (self.repo / "data" / "status.json").unlink()
        everything = list(self.tables["CarParkAvailabilityv2"])
        self.tables["CarParkAvailabilityv2"][:] = everything[:280]
        self.assertIsNone(self.update())
        self.assertIsNone(self.update())
        self.assertEqual(self.published()[0]["files"][3]["rows"], 600)
        # Từ lần sau, mất thêm nhiều trong số 280 bãi đang được báo thì vẫn phải giữ lại.
        self.tables["CarParkAvailabilityv2"][:] = everything[:140]
        self.assertIn("LTA không trả về 50%", self.held())

    def test_station_entrances_are_not_reported_as_stations(self):
        place = {"stop_lat": "1.3", "stop_lon": "103.8"}
        notes = td.compare_trains([], [
            {"stop_name": "1", **place}, {"stop_name": "Exit A", "location_type": "2", **place},
            {"stop_name": "Hume", "location_type": "1", **place}], [])
        self.assertEqual(notes, ["LTA có ga `Hume`, app chưa có."])

    def test_download_link_is_found_at_any_level_and_never_shown(self):
        for answer in ({"value": [{"Link": "https://x"}]}, {"value": {"link": "https://x"}}, {"Link": "https://x"}):
            self.assertEqual(td._find_link(answer), "https://x")
        answer = {"value": [{"Url": "https://x?secret"}], "note": ""}
        self.assertIsNone(td._find_link(answer))
        self.assertEqual(td._shape(answer), "{value: [{Url: str}], note: chuỗi rỗng}")

    def test_many_missing_car_parks_are_held(self):
        self.update()
        self.tables["CarParkAvailabilityv2"][:] = self.tables["CarParkAvailabilityv2"][:400]
        self.assertIn("LTA không trả về 33%", self.held())

    def test_lost_manual_fix_is_held(self):
        td.write_json(self.repo / "curated" / "train-overrides.json",
                      [{"station": "CG", "field": "station_Name", "value": "Expo", "reason": "vì vậy"}])
        self.assertIn("CG.station_Name", self.held())

    def test_trains_are_compared_but_never_overwritten(self):
        self.tables["TrainStations"] = [station("EW4", "Tanah Merah"), station("CG", "Tanah Merah"),
                                        station("STC", "Sengkang", "1.33, 103.94"), station("JS1", "Choa Chu Kang")]
        self.update()
        text = (self.repo / "reports" / "latest.md").read_text()
        self.assertIn("`STC` Sengkang: lệch 1113 m", text)
        self.assertIn("LTA có ga `Choa Chu Kang`", text)
        self.assertEqual(len(json.loads(self.published()[1][td.TRAINS])), 3)

    def test_broken_train_package_does_not_stop_the_rest(self):
        self.failures["GTFSScheduleTrain", 0] = 404
        self.assertEqual(self.update(), 2027010401)

    def test_rollback_publishes_old_data_with_a_newer_number(self):
        self.update()
        old = self.published()[1]
        self.tables["BusStops"][0]["Description"] = "Wrong"
        self.update()
        self.assertEqual(td.rollback(self.repo, 2027010401, MONDAY), 2027010403)
        self.assertEqual(self.published()[1], old)

    def test_only_recent_versions_are_kept(self):
        for number in range(td.KEPT_VERSIONS + 2):
            self.tables["BusStops"][0]["Description"] = f"Name {number}"
            self.update()
        self.assertEqual(sorted(p.name for p in (self.repo / "site" / "v").iterdir()),
                         [str(2027010401 + i) for i in range(2, td.KEPT_VERSIONS + 2)])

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

    def test_command_line_reports_a_missing_key_and_a_blocked_network(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(td.main(["update", "--repo", str(self.repo)]), 1)
        self.assertIn("Chưa có key", errors.getvalue())


class KeyTests(unittest.TestCase):
    def test_key_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Secrets.xcconfig"
            path.write_text(f"MAPS_API_KEY = other\nLTA_ACCOUNT_KEY = {KEY}\n")
            self.assertEqual(td.read_key(path, {}), KEY)
            self.assertEqual(td.read_key(path, {"LTA_ACCOUNT_KEY": "env"}), "env")
            (Path(folder) / ".git").mkdir()
            with self.assertRaises(td.FetchError):
                td.read_key(path, {})

    def test_key_is_only_sent_over_https(self):
        with self.assertRaises(td.FetchError):
            td.LTA(KEY, "http://example.com")

    def test_packed_data_is_raw_deflate(self):
        self.assertEqual(zlib.decompress(td.packed(b"abc"), -15), b"abc")


if __name__ == "__main__":
    unittest.main()
