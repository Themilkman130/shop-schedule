"""Tests for the ShopMonkey -> board mapping. All data here is made up."""
import unittest
from datetime import datetime, timezone

from shop_sync.sync import desired_state, part_state, parts_summary, service_summary, done_lines, done_today, labor_summary, pencil_matches, plan_writes
from zoneinfo import ZoneInfo

CFG = {
    "timezone": "America/Los_Angeles",
    "in_shop_statuses": ["Diagnosis", "Parts Hold", "In Progress", "Ready For Pickup"],
    "upcoming_statuses": ["New Work Request", "Scheduled"],
    "work_done_statuses": ["Ready For Pickup"],
    "techs": ["Ann B.", "Cal D."],
    "default_tech_hours": 8,
    "appointment_days_ahead": 90,
    "request_gap_seconds": 0,
    "max_writes_per_batch": 3,
}
NOW = datetime(2026, 11, 5, 18, 0, tzinfo=timezone.utc)  # 10:00 Pacific
TZ = ZoneInfo("America/Los_Angeles")

STATUSES = [{"id": f"w{i}", "name": n} for i, n in enumerate(
    ["New Work Request", "Scheduled", "Diagnosis", "Parts Hold", "In Progress", "Ready For Pickup", "AR DUE"])]
USERS = [
    {"id": "u1", "firstName": "Ann", "lastName": "Baker"},
    {"id": "u2", "firstName": "Cal", "lastName": " Diaz"},
    {"id": "u3", "firstName": "Sam", "lastName": "Writer"},
]


def svc(status, *lines, **kw):
    return {"authorizationStatus": status, "labors": [
        {"hours": h, "technicianId": t, "completed": done} for h, t, done in lines], **kw}


def order(oid, wf, **kw):
    return {"id": oid, "number": oid[-3:], "workflowStatusId": wf, "archived": False, "deleted": False,
            "vehicleId": "v-" + oid, "customerId": "c-" + oid, "assignedTechnicianIds": [],
            "workflowStatusDate": "2026-11-05T15:00:00Z", "dueDate": None, "name": "Brakes", **kw}


def snapshot(**over):
    sm = {
        "statuses": STATUSES, "users": USERS,
        "orders": [
            order("o-101", "w4", assignedTechnicianIds=["u1", "u2"]),
            order("o-102", "w6"),  # AR DUE: off the lot
            order("o-103", "w1", assignedTechnicianIds=["u1"]),  # Scheduled: upcoming only
        ],
        "services": {
            "o-101": [
                svc("Authorized", (2, "u1", False), (1, "u1", True), (1.5, "u2", False)),
                svc("NotAuthorized", (3, "u2", False), (0.5, "u3", False)),
                svc("NotAuthorized", (9, "u1", False), deferredDate="2026-11-01"),
            ],
            "o-103": [svc("NotAuthorized", (4, "u1", False))],
        },
        "vehicles": [{"id": "v-o-101", "year": 2019, "make": "Ford", "model": "F-150", "color": "White"}],
        "customers": [{"id": "c-o-101", "lastName": "Smith", "firstName": "Jo"}],
        "appointments": [
            {"id": "a1", "orderId": "o-103", "order": order("o-103", "w1"), "startDate": "2026-11-06T16:00:00Z",
             "endDate": "2026-11-06T17:00:00Z", "customer": {"lastName": "Jones"},
             "vehicle": {"year": 2020, "make": "Honda", "model": "CR-V"}, "name": "60k service"},
            {"id": "a2", "orderId": "o-101", "order": order("o-101", "w4"), "startDate": "2026-11-05T16:00:00Z",
             "customer": {"lastName": "Smith"}, "vehicle": {}},
            {"id": "a3", "orderId": None, "order": None, "startDate": "2026-11-07T17:00:00Z",
             "customer": {"companyName": "Acme Fleet"}, "vehicle": {}, "name": "Fleet check"},
            {"id": "a4", "orderId": None, "order": None, "startDate": "2026-11-08T17:00:00Z",
             "customer": {"lastName": "Gone"}, "vehicle": {}, "cancellationNote": "called off"},
        ],
    }
    sm.update(over)
    return sm


class LaborTests(unittest.TestCase):
    def test_split_per_tech_and_authorization(self):
        lab = labor_summary(snapshot()["services"]["o-101"], {"u1": "Ann B.", "u2": "Cal D."})
        self.assertEqual(lab["smHoursLeft"], 7.0)  # 2 + 1.5 + 3 + 0.5; done and deferred lines skipped
        self.assertEqual(lab["smAuthHoursLeft"], 3.5)
        self.assertEqual(lab["techHours"], {"Ann B.": {"left": 2.0, "auth": 2.0}, "Cal D.": {"left": 4.5, "auth": 1.5}})
        self.assertEqual(lab["unassignedHours"], 0.5)

    def test_line_without_tech_goes_to_sole_order_tech(self):
        lines = [svc("NotAuthorized", (2, None, False), (1, "u3", False))]
        lab = labor_summary(lines, {"u1": "Ann B."}, "Ann B.")
        self.assertEqual(lab["techHours"], {"Ann B.": {"left": 2.0, "auth": 0.0}})
        self.assertEqual(lab["unassignedHours"], 1.0)  # a named non-tech stays unassigned
        self.assertEqual(labor_summary(lines, {"u1": "Ann B."})["unassignedHours"], 3.0)

    def test_completed_lines_count_as_done(self):
        lab = labor_summary(snapshot()["services"]["o-101"], {"u1": "Ann B.", "u2": "Cal D."})
        self.assertEqual(lab["smHoursDone"], 1.0)  # the ticked 1 h line; deferred work isn't counted

    def test_work_done_status_clears_every_line(self):
        lab = labor_summary(snapshot()["services"]["o-101"], {"u1": "Ann B.", "u2": "Cal D."}, work_done=True)
        self.assertEqual((lab["smHoursLeft"], lab["smHoursDone"], lab["techHours"], lab["unassignedHours"]),
                         (0.0, 8.0, {}, 0.0))

    def test_done_lines_keyed_by_labor_id(self):
        svcs = [{"labors": [{"id": "L1", "hours": 2, "technicianId": "u1", "completed": True},
                            {"hours": 1.5, "technicianId": None, "completed": True},
                            {"id": "L3", "hours": 3, "technicianId": "u1", "completed": False}]}]
        self.assertEqual(done_lines("o-9", svcs, {"u1": "Ann B."}, "Cal D."),
                         {"L1": ["Ann B.", 2.0], "o-9:0:1": ["Cal D.", 1.5]})
        self.assertEqual(sorted(done_lines("o-9", svcs, {"u1": "Ann B."}, work_done=True)), ["L1", "L3", "o-9:0:1"])


class DesiredTests(unittest.TestCase):
    def setUp(self):
        self.d = desired_state(snapshot(), CFG)

    def test_only_in_shop_orders_become_vehicles(self):
        self.assertEqual(list(self.d["vehicles"]), ["sm-o-o-101"])
        v = self.d["vehicles"]["sm-o-o-101"]
        self.assertEqual((v["stage"], v["customer"], v["make"], v["year"]), ("In Progress", "Smith", "Ford", "2019"))
        self.assertEqual(v["tech"], "Cal D.")  # most hours left
        self.assertEqual(v["orderTechs"], ["Ann B.", "Cal D."])

    def test_tags_from_order(self):
        sm = snapshot()
        sm["orders"][0]["labels"] = [{"id": "l1", "name": "Comeback", "color": "#ff0000"}, {"name": "comeback"}, "Fleet"]
        d = desired_state(sm, CFG)
        self.assertEqual(d["vehicles"]["sm-o-o-101"]["tags"], [{"name": "Comeback", "color": "#ff0000"}, {"name": "Fleet", "color": ""}])
        self.assertIn("labels:list", d["tagFields"])
        self.assertEqual(self.d["vehicles"]["sm-o-o-101"]["tags"], [])

    def test_service_summary_counts_parts_on_authorized_services_only(self):
        svcs = [
            {"name": "Brakes", "authorizationStatus": "Authorized", "labors": [{"hours": 2, "completed": True}, {"hours": 1}],
             "parts": [{"quantity": 2, "receivedQuantity": 2}, {"status": "Ordered"}]},
            {"name": "Wipers", "authorizationStatus": "Pending", "parts": [{"status": "Ordered"}]},
            {"name": "Later", "authorizationStatus": "Authorized", "recommended": True, "parts": [{"status": "Ordered"}]},
        ]
        s = service_summary(svcs)
        self.assertEqual((s["servicesAuth"], s["authPartsTotal"], s["authPartsIn"], s["authPartsWaiting"]), (1, 2, 1, 1))
        self.assertEqual([r["name"] for r in s["services"]], ["Brakes", "Wipers"])
        self.assertEqual((s["services"][0]["hours"], s["services"][0]["hoursLeft"]), (3, 1))
        self.assertFalse(s["services"][1]["auth"])

    def test_part_states_from_shopmonkey_purchase_status(self):
        # Real part lines (Dec 4 sync): purchaseStatus is Fulfilled, Ordered or empty.
        self.assertEqual(part_state({"inventoryStatus": "OnEstimate", "purchaseStatus": "Fulfilled", "quantity": 1}), "in")
        self.assertEqual(part_state({"inventoryStatus": "None", "purchaseStatus": "Ordered", "quantity": 2}), "waiting")
        self.assertEqual(part_state({"inventoryStatus": "OnEstimate", "purchaseStatus": None, "quantity": 1}), "unknown")

    def test_part_states(self):
        self.assertEqual(part_state({"quantity": 2, "fulfilledQuantity": 2}), "in")
        self.assertEqual(part_state({"quantity": 2, "fulfilledQuantity": 1}), "waiting")
        self.assertEqual(part_state({"received": True}), "in")
        self.assertEqual(part_state({"ordered": True, "received": False}), "waiting")
        self.assertEqual(part_state({"status": "Ordered"}), "waiting")
        self.assertEqual(part_state({"status": "Received"}), "in")
        self.assertEqual(part_state({"name": "Rotor"}), "unknown")
        svcs = [{"parts": [{"received": True}, {"status": "Back Order"}, {"name": "x"}]},
                {"recommended": True, "parts": [{"received": False}]}]
        self.assertEqual(parts_summary(svcs), {"partsTotal": 3, "partsIn": 1, "partsWaiting": 1})

    def test_service_advisor_from_order(self):
        sm = snapshot()
        sm["orders"][0]["serviceWriterId"] = "u3"
        d = desired_state(sm, CFG)
        self.assertEqual(d["vehicles"]["sm-o-o-101"]["advisor"], "Sam W.")
        self.assertEqual(d["advisorFields"], ["serviceWriterId"])
        self.assertEqual(self.d["vehicles"]["sm-o-o-101"]["advisor"], "")

    def test_car_keeps_its_booked_arrival(self):
        # a2 is o-101's appointment: the car arrived, so the appointment is gone but its time stays on the car
        self.assertEqual(self.d["vehicles"]["sm-o-o-101"]["apptStart"], "2026-11-05T16:00:00Z")

    def test_appointments_skip_arrived_and_cancelled(self):
        self.assertEqual(sorted(self.d["appointments"]), ["sm-a-a1", "sm-a-a3"])
        a1 = self.d["appointments"]["sm-a-a1"]
        self.assertEqual((a1["hours"], a1["authHours"], a1["tech"], a1["day"]), (4.0, 0.0, "Ann B.", "2026-11-06"))
        self.assertEqual(self.d["appointments"]["sm-a-a3"]["customer"], "Acme Fleet")

    def test_car_in_work_done_status_has_no_hours_left(self):
        sm = snapshot()
        sm["orders"][0]["workflowStatusId"] = "w5"  # Ready For Pickup, with lines nobody ticked
        d = desired_state(sm, CFG)
        v = d["vehicles"]["sm-o-o-101"]
        self.assertEqual((v["smHoursLeft"], v["smHoursDone"], v["techHours"]), (0.0, 8.0, {}))
        self.assertEqual(sorted(d["doneLines"]), [f"o-101:{i}:{j}" for i, j in ((0, 0), (0, 1), (0, 2), (1, 0), (1, 1))])

    def test_tech_names_tolerate_spacing(self):
        self.assertEqual(self.d["techLabels"], ["Ann B.", "Cal D."])


class DoneTodayTests(unittest.TestCase):
    def test_first_run_only_records_what_is_already_done(self):
        d = done_today(None, {"a": ["Ann B.", 2.0]}, "2026-11-05")
        self.assertEqual((d["techs"], d["lines"], d["known"]), ({}, {}, ["a"]))

    def test_newly_done_lines_count_once(self):
        d1 = done_today(None, {"a": ["Ann B.", 2.0]}, "2026-11-05")
        d2 = done_today(d1, {"a": ["Ann B.", 2.0], "b": ["Ann B.", 5.5], "c": ["", 1.0]}, "2026-11-05")
        self.assertEqual(d2["techs"], {"": 1.0, "Ann B.": 5.5})
        d3 = done_today(d2, {"a": ["Ann B.", 2.0], "b": ["Ann B.", 5.5], "c": ["", 1.0],
                             "d": ["Ann B.", 4.0]}, "2026-11-05")
        self.assertEqual(d3["techs"], {"": 1.0, "Ann B.": 9.5})  # over an 8 h day: shown as it is
        self.assertEqual(done_today(d3, {"a": ["Ann B.", 2.0]}, "2026-11-05")["techs"], d3["techs"])  # car left: hours stay

    def test_new_day_starts_at_zero(self):
        d1 = done_today({"day": "2026-11-04", "known": ["a"], "lines": {"x": ["Ann B.", 3.0]}},
                        {"a": ["Ann B.", 2.0], "b": ["Cal D.", 1.0]}, "2026-11-05")
        self.assertEqual((d1["day"], d1["techs"]), ("2026-11-05", {"Cal D.": 1.0}))


class PencilTests(unittest.TestCase):
    def test_same_customer_same_local_day(self):
        p = {"customer": "smith", "start": "2026-11-06T00:30:00Z"}  # Nov 5, 4:30 pm Pacific
        self.assertTrue(pencil_matches(p, {"customer": "Smith", "start": "2026-11-05T16:00:00Z"}, TZ))
        self.assertFalse(pencil_matches(p, {"customer": "Smith", "start": "2026-11-06T16:00:00Z"}, TZ))
        self.assertFalse(pencil_matches(p, {"customer": "Jones", "start": "2026-11-05T16:00:00Z"}, TZ))


class PlanTests(unittest.TestCase):
    def board(self):
        return {
            "vehicles": {
                "s1": {"sample": True, "ro": "1"},
                "sm-o-o-101": {"source": "shopmonkey", "stage": "Diagnosis", "spot": "Bay 2", "note": "keep me",
                               "hoursLeft": 3},
                "sm-o-old": {"source": "shopmonkey", "stage": "Ready For Pickup"},
                "hand": {"ro": "999"},
            },
            "appointments": {
                "p1": {"tentative": True, "customer": "Jones", "start": "2026-11-06T18:00:00Z"},
                "p2": {"tentative": True, "customer": "Nobody", "start": "2026-11-06T18:00:00Z"},
                "sa1": {"sample": True},
            },
            "config": {"shop": {"sample": True, "open": "07:30", "techs": [{"name": "Mike"}]}},
        }

    def versions(self, board):
        return {f"{c}/{i}": 4 for c, docs in board.items() for i in docs}

    def plan(self):
        b = self.board()
        return plan_writes(desired_state(snapshot(), CFG), b, self.versions(b), CFG, NOW)

    def writes(self, r):
        return [w for b in r["batches"] for w in b]

    def test_board_fields_never_written(self):
        upd = next(w for w in self.writes(self.plan()) if w["doc_id"] == "sm-o-o-101")
        self.assertEqual(upd["op"], "update")
        self.assertEqual(upd["if_version"], 4)
        for k in ("spot", "note", "schedOrder", "hoursLeft"):
            self.assertNotIn(k, upd["data"])
        self.assertEqual(upd["data"]["stage"], "In Progress")

    def test_removals(self):
        ops = {(w["collection"], w["doc_id"]): w["op"] for w in self.writes(self.plan())}
        self.assertEqual(ops[("vehicles", "sm-o-old")], "delete")
        self.assertEqual(ops[("vehicles", "s1")], "delete")
        self.assertEqual(ops[("appointments", "sa1")], "delete")
        self.assertEqual(ops[("appointments", "p1")], "delete")  # matched appointment a1
        self.assertNotIn(("appointments", "p2"), ops)
        self.assertNotIn(("vehicles", "hand"), ops)  # not ours: left alone

    def test_new_docs_have_no_version_and_batches_are_capped(self):
        r = self.plan()
        self.assertTrue(all(len(b) <= 3 for b in r["batches"]))
        new = [w for w in self.writes(r) if w["doc_id"].startswith("sm-a-")]
        self.assertTrue(new and all(w["op"] == "set" and "if_version" not in w for w in new))

    def test_sample_techs_replaced_keeping_shop_hours(self):
        cfgw = next(w for w in self.writes(self.plan()) if (w["collection"], w["doc_id"]) == ("config", "shop"))
        self.assertEqual([t["name"] for t in cfgw["data"]["techs"]], ["Ann B.", "Cal D."])
        self.assertEqual(cfgw["data"]["open"], "07:30")
        self.assertNotIn("sample", cfgw["data"])

    def test_second_run_is_quiet(self):
        b = self.board()
        d = desired_state(snapshot(), CFG)
        first = plan_writes(d, b, self.versions(b), CFG, NOW)
        for w in self.writes(first):
            docs = b.setdefault(w["collection"], {})
            if w["op"] == "delete":
                docs.pop(w["doc_id"])
            elif w["op"] == "set":
                docs[w["doc_id"]] = dict(w["data"])
            else:
                docs[w["doc_id"]].update(w["data"])
        second = plan_writes(d, b, self.versions(b), CFG, NOW)
        self.assertEqual([(w["collection"], w["doc_id"]) for w in self.writes(second)], [("config", "sync")])

    def test_hours_done_today_written_to_config(self):
        b = self.board()
        b["config"]["done"] = {"day": "2026-11-05", "known": [], "lines": {}, "techs": {}}
        w = next(w for w in self.writes(plan_writes(desired_state(snapshot(), CFG), b, self.versions(b), CFG, NOW))
                 if (w["collection"], w["doc_id"]) == ("config", "done"))
        self.assertEqual((w["op"], w["if_version"], w["data"]["techs"]), ("set", 4, {"Ann B.": 1.0}))

    def test_missing_version_is_an_error(self):
        b = self.board()
        with self.assertRaises(ValueError):
            plan_writes(desired_state(snapshot(), CFG), b, {}, CFG, NOW)

    def test_empty_shopmonkey_keeps_samples(self):
        b = self.board()
        empty = desired_state(snapshot(orders=[], appointments=[]), CFG)
        ops = {(w["collection"], w["doc_id"]) for w in self.writes(plan_writes(empty, b, self.versions(b), CFG, NOW))}
        self.assertNotIn(("vehicles", "s1"), ops)
        self.assertNotIn(("config", "shop"), ops)
        self.assertNotIn(("config", "sync"), ops)


if __name__ == "__main__":
    unittest.main()
