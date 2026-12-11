import unittest
from datetime import datetime, timezone

from shop_sync.fetch import fetch_snapshot
from shop_sync.shopmonkey import Client, ShopMonkeyError


class FakeClient(Client):
    """Serves pages from a list of canned responses, recording each request."""

    def __init__(self, pages):
        super().__init__(gap_seconds=0)
        self.pages = list(pages)
        self.requests = []

    def _get(self, path, params=None):
        self.requests.append((path, params))
        return self.pages.pop(0)


def page(ids, total, more):
    return {"data": [{"id": i} for i in ids], "meta": {"total": total, "hasMore": more}}


class ListPagingTests(unittest.TestCase):
    def test_keeps_paging_when_has_more_is_wrong(self):
        c = FakeClient([page(range(100), 106, True), page([100], 106, False), page(range(101, 106), 106, False)])
        self.assertEqual(len(c.list("order")), 106)

    def test_short_list_still_refused_with_page_details(self):
        c = FakeClient([page(range(100), 106, True), page(range(95, 101), 106, False), page(range(95, 101), 106, False)])
        with self.assertRaisesRegex(ShopMonkeyError, r"101 of 106 rows \(pages: 100/100 new, 6/1 new, 6/0 new\)"):
            c.list("order")

    def test_single_page(self):
        c = FakeClient([page(range(30), 30, False)])
        self.assertEqual(len(c.list("order")), 30)
        self.assertEqual(len(c.requests), 1)


class FetchTests(unittest.TestCase):
    CFG = {"timezone": "America/Los_Angeles", "appointment_days_ahead": 7,
           "in_shop_statuses": ["In Progress"], "upcoming_statuses": ["Scheduled"]}

    def test_orders_asked_for_by_board_statuses_only(self):
        statuses = {"data": [{"id": "w1", "name": "In Progress"}, {"id": "w2", "name": "Invoiced"},
                             {"id": "w3", "name": "Scheduled"}], "meta": {"total": 3}}
        empty = {"data": [], "meta": {"total": 0}}
        c = FakeClient([statuses, empty, empty, empty])
        fetch_snapshot(c, self.CFG, datetime(2026, 12, 11, 20, tzinfo=timezone.utc))
        path, params = c.requests[2]
        self.assertEqual(path, "order")
        self.assertIn('"workflowStatusId":{"in":["w1","w3"]}', params["where"])

    def test_missing_statuses_is_an_error(self):
        c = FakeClient([{"data": [{"id": "w2", "name": "Invoiced"}], "meta": {}}, {"data": [], "meta": {}}])
        with self.assertRaises(ShopMonkeyError):
            fetch_snapshot(c, self.CFG, datetime(2026, 12, 11, 20, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
