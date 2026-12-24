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
