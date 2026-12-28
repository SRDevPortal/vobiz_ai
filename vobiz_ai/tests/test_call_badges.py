from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from vobiz_ai.api import call_log


class BadgeTests(TestCase):
    def test_single_call_log_query_for_distinct_permitted_leads(self):
        db = MagicMock()
        db.sql.return_value = [frappe._dict(
            crm_lead="A", total=3, connected=2, missed=1, unread_count=1,
            latest_call_log="LOG", latest_query_time="2026-12-24 12:00:00",
        )]
        with (
            patch.object(frappe, "db", db),
            patch.object(frappe, "local", frappe._dict(flags=frappe._dict(in_test=True))),
            patch.object(frappe, "get_all", return_value=[frappe._dict(name="A")]),
            patch.object(frappe.utils, "now_datetime", return_value="2026-12-24 12:00:00"),
            patch.object(call_log, "_can_read_crm_lead", side_effect=lambda name: name == "A") as allowed,
            patch.object(call_log, "_lead_call_badges_cache_key"),
            patch.object(call_log, "_cache_get", return_value=None),
            patch.object(call_log, "_cache_set"),
        ):
            result = call_log.get_lead_call_badges(["A", "A", "DENIED"])
        self.assertEqual(allowed.call_count, 2)
        db.sql.assert_called_once()
        self.assertEqual(db.sql.call_args.args[1]["leads"], ("A",))
        self.assertEqual(list(result), ["A"])
        self.assertEqual(result["A"]["notification_count"], 1)
        self.assertEqual(result["A"]["latest_call_log"], "LOG")

    def test_recompute_pages_distinct_leads_and_skips_unchanged_counts(self):
        db = MagicMock()
        db.sql.side_effect = [["A","B"], (), [(1,)], []]
        leads = [frappe._dict(name="A", vobiz_call_alert_count=1),
                 frappe._dict(name="B", vobiz_call_alert_count=0)]
        with (
            patch.object(frappe, "db", db),
            patch.object(frappe, "get_meta"),
            patch.object(frappe, "clear_document_cache") as clear,
            patch.object(frappe, "get_all", return_value=leads),
            patch.object(call_log, "_get_unread_call_counts", return_value={"A":1,"B":2}) as count,
        ):
            self.assertEqual(call_log.recompute_lead_unread_call_alerts(), {"updated": 1})
        count.assert_called_once()
        clear.assert_called_once_with("CRM Lead", "B")
        self.assertEqual(db.sql.call_args_list[1].args[1], (2,"B",None,0))
        self.assertEqual(db.sql.call_args.args[1], ("B",))

    def test_summary_and_lock_contention(self):
        db = MagicMock()
        db.sql.return_value = [frappe._dict(crm_lead="A", unread_count=2, latest_query_time="now")]
        db.get_value.side_effect = [frappe._dict(vobiz_call_alert_count=2), frappe.QueryTimeoutError]
        with (
            patch.object(frappe, "db", db),
            patch.object(frappe, "get_meta"),
            patch.object(frappe, "get_all", return_value=[frappe._dict(name="A")]),
            patch.object(frappe.utils, "now_datetime", return_value="2026-12-24 12:00:00"),
            patch.object(call_log, "_can_read_crm_lead", side_effect=lambda name: name == "A"),
            patch.object(call_log, "_lead_call_badges_cache_key", return_value="base"),
            patch.object(call_log, "_cache_get", return_value=None) as cache,
            patch.object(call_log, "_cache_set"),
        ):
            result = call_log.get_lead_call_badges(["A", "B"], "1")
            cache.assert_called_once_with("base:summary")
            self.assertEqual(result, {"A": {"notification_count": 2, "latest_query_time": "now"}})
            self.assertNotIn("ROW_NUMBER", db.sql.call_args.args[0])
            self.assertEqual(db.sql.call_args.args[1]["leads"], ("A",))
            self.assertTrue(call_log.mark_lead_calls_read("A")["busy"])
            self.assertFalse(db.get_value.call_args.kwargs["wait"])
            db.set_value.assert_not_called()
            db.commit.assert_not_called()
