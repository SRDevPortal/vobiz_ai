from __future__ import annotations

import hashlib
import json
import secrets

import frappe

from vobiz_ai.api.processing import _sync_linked_summaries
from vobiz_ai.api.utils import find_by_phone, normalize_phone


LEAD_CALL_BADGES_CACHE_TTL = 30


def make_outbound_call_key() -> str:
	return f"CTC-{secrets.token_urlsafe(18)}"


def create_outbound_call_log(
	*,
	reference_doctype: str,
	reference_name: str,
	phone_field: str | None,
	customer_number: str,
	user_mobile: str,
	caller_id: str,
	call_flow: str,
	user: str | None = None,
	callback_token: str | None = None,
):
	doc = frappe.get_doc(
		{
			"doctype": "Vobiz Call Log",
			"call_key": make_outbound_call_key(),
			"source_app": "vobiz_click_to_call",
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"phone_field": phone_field,
			"user": user or frappe.session.user,
			"user_mobile": user_mobile,
			"agent_number": user_mobile,
			"customer_number": customer_number,
			"normalized_customer_number": normalize_phone(customer_number),
			"caller_id": caller_id,
			"did_number": caller_id,
			"normalized_did": normalize_phone(caller_id),
			"call_flow": call_flow or "Customer First",
			"direction": "Outgoing",
			"status": "Queued",
			"callback_token": callback_token or secrets.token_urlsafe(24),
			"recording_status": "Not Started",
			"transcript_status": "Not Requested",
			"ai_status": "Pending",
			"ai_disposition_status": "Not Requested",
			"cdr_sync_status": "Not Synced",
			"currency": "INR",
		}
	)
	sync_reference_links(doc)
	doc.insert(ignore_permissions=True)
	return doc


def callback_history(raw_callbacks, event: str, payload: dict) -> tuple[str, str]:
	"""Build both legacy fields from one bounded, serialized history."""
	try:
		rows = json.loads(raw_callbacks or "[]")
	except (ValueError, TypeError):
		rows = []
	if not isinstance(rows, list):
		rows = []
	safe_payload = dict(payload or {})
	safe_payload.pop("token", None)
	safe_payload.pop("cmd", None)
	rows.append({"event": event, "received_at": frappe.utils.now(), "payload": safe_payload})
	history = json.dumps(rows[-50:], separators=(",", ":"), default=str)
	# raw_payload is Long Text. Escape markup in JSON so Frappe's HTML
	# sanitizer cannot rewrite callback contents during the document save.
	history = history.replace("<", r"\u003c").replace(">", r"\u003e")
	return history, '{"callbacks":' + history + '}'


def append_callback(call_log: str, event: str, payload: dict) -> None:
	"""Append history under a row lock without running call lifecycle hooks.

	The calling worker owns the transaction. A locking read sees the latest
	committed history under REPEATABLE READ. Logging does not update modified:
	history traffic is not evidence that the call is still active.
	"""
	try:
		result = frappe.db.sql(
			"SELECT raw_callbacks FROM `tabVobiz Call Log` WHERE name=%s FOR UPDATE",
			(call_log,),
		)
		if not result:
			return
		history, wrapped = callback_history(result[0][0], event, payload)
		frappe.db.sql(
			"UPDATE `tabVobiz Call Log` SET raw_callbacks=%s, raw_payload=%s WHERE name=%s",
			(history, wrapped, call_log),
		)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as exc:
		# execute_job rolls back and retries the whole transaction.
		raise frappe.RetryBackgroundJobError from exc


def sync_reference_links(call_log_doc) -> None:
	if call_log_doc.reference_doctype == "CRM Lead":
		call_log_doc.crm_lead = call_log_doc.reference_name
	elif call_log_doc.reference_doctype == "Patient":
		call_log_doc.patient = call_log_doc.reference_name

	if call_log_doc.crm_lead or call_log_doc.patient:
		return

	customer_number = call_log_doc.customer_number or call_log_doc.normalized_customer_number
	if not customer_number:
		return

	call_log_doc.patient = find_by_phone("Patient", ("mobile", "phone"), customer_number)
	call_log_doc.crm_lead = find_by_phone("CRM Lead", ("mobile_no", "phone"), customer_number)
	if call_log_doc.patient:
		call_log_doc.caller_classification = "Patient"
	elif call_log_doc.crm_lead:
		call_log_doc.caller_classification = "Old Lead"


def sync_linked_summaries(call_log_doc) -> None:
	try:
		_sync_linked_summaries(call_log_doc)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Vobiz linked summary sync failed")


def _lead_call_badges_cache_key(allowed: list[str], seen_at: dict) -> str:
	payload = {
		"user": frappe.session.user,
		"leads": sorted(allowed),
		"seen_at": {lead: str(seen_at.get(lead) or "") for lead in sorted(allowed)},
	}
	digest = hashlib.sha1(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
	return f"vobiz_ai:lead_call_badges:{digest}"


def _cache_get(key: str):
	try:
		return frappe.cache().get_value(key)
	except Exception:
		return None


def _cache_set(key: str, value) -> None:
	try:
		frappe.cache().set_value(key, value, expires_in_sec=LEAD_CALL_BADGES_CACHE_TTL)
	except Exception:
		pass


def _badge_candidates(names: list[str]) -> dict:
	"""A lead without any calls cannot contribute to either badge response."""
	rows = frappe.db.sql(
		"""
		SELECT lead.name, lead.vobiz_calls_seen_at
		FROM `tabCRM Lead` lead
		WHERE lead.name IN %(names)s
		  AND EXISTS (
			SELECT 1 FROM `tabVobiz Call Log` log WHERE log.crm_lead = lead.name
		  )
		""",
		{"names": tuple(names)},
		as_dict=True,
	)
	return {row.name: row.vobiz_calls_seen_at for row in rows}


@frappe.whitelist()
def get_lead_call_badges(lead_names=None, summary_only=False):
	if isinstance(lead_names, str):
		try:
			lead_names = json.loads(lead_names)
		except Exception:
			lead_names = [lead_names]
	if not isinstance(lead_names, (tuple, list)):
		return {}
	lead_names = [item for item in lead_names if item][:100]
	names = list(dict.fromkeys(name for name in lead_names if isinstance(name, str)))
	if not names:
		return {}

	# Candidate selection grants no access. Recheck document permission on
	# every request, including cache hits, before reading any badge data.
	candidates = _badge_candidates(names)
	seen_at = {}
	for name in names:
		if name not in candidates:
			continue
		try:
			if _can_read_crm_lead(name):
				seen_at[name] = candidates[name]
		except Exception:
			continue
	if not seen_at:
		return {}

	allowed = list(seen_at)
	summary_only = bool(frappe.utils.cint(summary_only))
	cache_key = _lead_call_badges_cache_key(allowed, seen_at)
	if summary_only:
		cache_key += ":summary"
	cached = _cache_get(cache_key)
	if cached is not None:
		return cached

	if summary_only:
		# The Desk list needs neither status totals nor the latest log ID.
		rows = frappe.db.sql(
			"""
			SELECT log.crm_lead,
				SUM(CASE WHEN log.creation > COALESCE(lead.vobiz_calls_seen_at, %(cutoff)s)
					THEN 1 ELSE 0 END) AS unread_count,
				MAX(COALESCE(log.start_time, log.event_timestamp, log.modified, log.creation)) AS latest_query_time
			FROM `tabVobiz Call Log` log
			LEFT JOIN `tabCRM Lead` lead ON lead.name = log.crm_lead
			WHERE log.crm_lead IN %(leads)s
			GROUP BY log.crm_lead
			""",
			{"leads": tuple(allowed), "cutoff": frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-90)},
			as_dict=True,
		)
		out = {
			row.crm_lead: {"notification_count": int(row.unread_count or 0), "latest_query_time": row.latest_query_time}
			for row in rows
		}
		_cache_set(cache_key, out)
		return out

	# Rank once and aggregate only the leads that passed document permissions.
	rows = frappe.db.sql(
		"""
		SELECT crm_lead, COUNT(*) AS total,
			SUM(CASE WHEN status IN ('Completed', 'Connected', 'Customer Answered', 'Agent Answered', 'In Progress') THEN 1 ELSE 0 END) AS connected,
			SUM(CASE WHEN status IN ('No Answer', 'Busy', 'Failed', 'Canceled', 'Cancelled') THEN 1 ELSE 0 END) AS missed,
			SUM(CASE WHEN creation > seen_cutoff THEN 1 ELSE 0 END) AS unread_count,
			MAX(call_time) AS latest_query_time,
			MAX(CASE WHEN row_num = 1 THEN name END) AS latest_call_log
		FROM (
			SELECT log.name, log.crm_lead, log.status, log.creation,
				COALESCE(log.start_time, log.event_timestamp, log.modified, log.creation) AS call_time,
				COALESCE(lead.vobiz_calls_seen_at, %(recent_cutoff)s) AS seen_cutoff,
				ROW_NUMBER() OVER (
					PARTITION BY log.crm_lead
					ORDER BY COALESCE(log.start_time, log.event_timestamp, log.modified, log.creation) DESC,
						log.name DESC
				) AS row_num
			FROM `tabVobiz Call Log` log
			LEFT JOIN `tabCRM Lead` lead ON lead.name = log.crm_lead
			WHERE log.crm_lead IN %(leads)s
		) ranked
		GROUP BY crm_lead
		""",
		{"leads": tuple(allowed), "recent_cutoff": frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-90)},
		as_dict=True,
	)
	out = {}
	for row in rows:
		out[row.crm_lead] = {
			"total": int(row.total or 0),
			"connected": int(row.connected or 0),
			"missed": int(row.missed or 0),
			"notification_count": int(row.unread_count or 0),
			"latest_query_time": row.latest_query_time,
			"latest_call_log": row.latest_call_log,
		}
	_cache_set(cache_key, out)
	return out


def _get_unread_call_counts(leads: list[str], seen_at: dict) -> dict:
	out = {lead: 0 for lead in leads}
	if not leads:
		return out

	recent_cutoff = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-90)
	rows = frappe.db.sql(
		"""
		SELECT
			log.crm_lead,
			COUNT(*) AS count
		FROM `tabVobiz Call Log` log
		WHERE log.crm_lead IN %(leads)s
		  AND log.creation > COALESCE(
			(
				SELECT lead.vobiz_calls_seen_at
				FROM `tabCRM Lead` lead
				WHERE lead.name = log.crm_lead
				  AND lead.vobiz_calls_seen_at IS NOT NULL
				  AND lead.vobiz_calls_seen_at != ''
			),
			%(recent_cutoff)s
		  )
		GROUP BY log.crm_lead
		""",
		{"leads": tuple(leads), "recent_cutoff": recent_cutoff},
		as_dict=True,
	)
	for row in rows:
		out[row.crm_lead] = int(row.count or 0)
	return out


def recompute_lead_unread_call_alerts():
	if not frappe.db.exists("DocType", "CRM Lead"):
		return {"updated": 0}
	meta = frappe.get_meta("CRM Lead")
	if not meta.get_field("vobiz_call_alert_count"):
		return {"updated": 0}

	# Maintenance job: page distinct links, not the full call history.
	cursor = ""
	updated = 0
	while True:
		page = frappe.db.sql(
			"""SELECT DISTINCT crm_lead FROM `tabVobiz Call Log`
			WHERE crm_lead > %s ORDER BY crm_lead LIMIT 200""",
			(cursor,), pluck=True,
		)
		if not page:
			break
		cursor = page[-1]
		leads = frappe.get_all(
			"CRM Lead", filters={"name": ["in", page]},
			fields=["name", "vobiz_calls_seen_at", "vobiz_call_alert_count"],
			order_by="name asc",
		)
		seen = {row.name: row.vobiz_calls_seen_at for row in leads}
		counts = _get_unread_call_counts(list(seen), seen)
		for lead in leads:
			count = counts[lead.name]
			if lead.vobiz_call_alert_count == count:
				continue
			# Don't overwrite a newer mark-read or call counter from another worker.
			frappe.db.sql(
				"""UPDATE `tabCRM Lead` SET vobiz_call_alert_count=%s
				WHERE name=%s AND vobiz_calls_seen_at <=> %s
				AND vobiz_call_alert_count <=> %s""",
				(count, lead.name, lead.vobiz_calls_seen_at, lead.vobiz_call_alert_count),
			)
			if frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
				frappe.clear_document_cache("CRM Lead", lead.name)
				updated += 1
		frappe.db.commit()
	return {"updated": updated}


@frappe.whitelist()
def mark_lead_calls_read(lead_name: str | None = None):
	if not lead_name:
		return {"updated": 0}
	if not _can_read_crm_lead(lead_name):
		frappe.throw("Not permitted")
	meta = frappe.get_meta("CRM Lead")
	if not meta.get_field("vobiz_call_alert_count"):
		return {"updated": 0}
	fields = ["vobiz_call_alert_count"]
	has_seen = bool(meta.get_field("vobiz_calls_seen_at"))
	if has_seen:
		fields.append("vobiz_calls_seen_at")
	lead = frappe.db.get_value("CRM Lead", lead_name, fields, as_dict=True)
	if not lead:
		return {"updated": 0}
	now = frappe.utils.now_datetime()
	seen = lead.get("vobiz_calls_seen_at")
	if not lead.vobiz_call_alert_count:
		cutoff = seen or frappe.utils.add_to_date(now, minutes=-90)
		if not has_seen or not frappe.db.get_value(
			"Vobiz Call Log", {"crm_lead": lead_name, "creation": [">", cutoff]}, "name", order_by=None
		):
			return {"updated": 0, "already_read": True}

	# A cosmetic update must never queue behind a lead save or clear a newer alert.
	try:
		current = frappe.db.get_value(
			"CRM Lead", lead_name, fields, as_dict=True, for_update=True, wait=False
		)
	except frappe.QueryTimeoutError:
		return {"updated": 0, "busy": True}
	if current != lead or (seen and frappe.utils.get_datetime(seen) > now):
		return {"updated": 0, "busy": True}
	values = {"vobiz_call_alert_count": 0}
	if has_seen:
		values["vobiz_calls_seen_at"] = now
	frappe.db.set_value("CRM Lead", lead_name, values, update_modified=False)
	return {"updated": 1}


def backfill_lead_call_alerts():
	if not frappe.db.exists("DocType", "CRM Lead"):
		return {"updated": 0}
	meta = frappe.get_meta("CRM Lead")
	rows = frappe.db.sql(
		"""
		SELECT
			crm_lead,
			COUNT(*) AS total,
			SUM(CASE WHEN status IN ('Completed', 'Connected', 'Customer Answered', 'Agent Answered', 'In Progress') THEN 1 ELSE 0 END) AS connected,
			SUM(CASE WHEN status IN ('No Answer', 'Busy', 'Failed', 'Canceled', 'Cancelled') THEN 1 ELSE 0 END) AS missed,
			MAX(COALESCE(start_time, event_timestamp, modified, creation)) AS latest_query_time
		FROM `tabVobiz Call Log`
		WHERE IFNULL(crm_lead, '') != ''
		GROUP BY crm_lead
		""",
		as_dict=True,
	)
	updated = 0
	for row in rows:
		values = {
			"vobiz_total_call_attempts": int(row.total or 0),
			"vobiz_connected_call_count": int(row.connected or 0),
			"vobiz_missed_call_count": int(row.missed or 0),
			"vobiz_latest_query_time": row.latest_query_time,
		}
		values = {key: value for key, value in values.items() if meta.get_field(key)}
		if values:
			frappe.db.set_value("CRM Lead", row.crm_lead, values, update_modified=False)
			updated += 1
	return {"updated": updated}


def reset_lead_unread_call_alerts():
	if not frappe.db.exists("DocType", "CRM Lead"):
		return {"updated": 0}
	for fieldname in ("vobiz_latest_query_time", "vobiz_call_alert_count", "vobiz_calls_seen_at"):
		name = frappe.db.get_value("Custom Field", {"dt": "CRM Lead", "fieldname": fieldname})
		if name:
			frappe.db.set_value(
				"Custom Field",
				name,
				{"in_standard_filter": 0, "in_list_view": 0},
				update_modified=False,
			)
	meta = frappe.get_meta("CRM Lead")
	if meta.get_field("vobiz_call_alert_count"):
		updated = frappe.db.count("CRM Lead", {"vobiz_call_alert_count": [">", 0]})
		frappe.db.sql(
			"""
			UPDATE `tabCRM Lead`
			SET vobiz_call_alert_count = 0
			WHERE IFNULL(vobiz_call_alert_count, 0) != 0
			"""
		)
	else:
		updated = 0
	if meta.get_field("vobiz_calls_seen_at"):
		frappe.db.sql(
			"""
			UPDATE `tabCRM Lead`
			SET vobiz_calls_seen_at = NOW()
			WHERE IFNULL(vobiz_calls_seen_at, '') = ''
			"""
		)
	frappe.clear_cache(doctype="CRM Lead")
	return {"updated": updated}


def _can_read_crm_lead(name: str) -> bool:
	try:
		return bool(frappe.has_permission("CRM Lead", "read", doc=name))
	except TypeError:
		return bool(frappe.has_permission("CRM Lead", "read", name))
	except Exception:
		return False
