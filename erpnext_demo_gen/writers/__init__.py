"""Writers execute a plan against the site.

ApiWriter goes through ERPNext's own insert and submit paths, per planned document:

    already in the registry     -> skip (a re-run resumes)
    depends on a missing one    -> record Skipped
    build fails                 -> roll back that document only; record Failed with
                                   its error; transient database conflicts are retried
    built                       -> record it; commit document and record together
"""

import time
import traceback
from dataclasses import dataclass, field
from datetime import date

import frappe

from erpnext_demo_gen.compat import get_company_account
from erpnext_demo_gen.dates import to_date
from erpnext_demo_gen.planner import PlannedDoc
from erpnext_demo_gen.registry import Run


class WriterAborted(Exception):
	pass


@dataclass
class WriteContext:
	"""Site facts the builders need, resolved once per run."""

	company: str
	abbr: str
	default_warehouse: str
	start_date: date
	territory: str
	selling_price_list: str
	buying_price_list: str
	tax_templates: dict = field(default_factory=dict)  # locale key (India: GST rate) -> Item Tax Template
	tax_registered: bool = True  # False with --unregistered: no tax on sales, purchase tax is a cost
	no_tax_category: str | None = None  # Tax Category of suppliers that charge no tax
	locale: object = None  # erpnext_demo_gen.locales.Locale
	locale_data: dict = field(default_factory=dict)  # whatever the locale's builders need
	bank_account: str = ""  # the demo's main Bank Account and its ledger (setup_banking)
	bank_ledger: str = ""
	cash_account: str = ""
	accounts: dict = field(default_factory=dict)  # role (main, collection) -> {ledger, bank_account}

	@classmethod
	def for_run(cls, run: Run, pack: dict, start_date: date) -> "WriteContext":
		from erpnext_demo_gen.locales import get_locale

		company = run.doc.company
		abbr = frappe.get_cached_value("Company", company, "abbr")
		locale = get_locale(pack)
		return cls(
			company=company,
			abbr=abbr,
			default_warehouse=f"{pack['company']['warehouses'][0]} - {abbr}",
			start_date=to_date(start_date),
			selling_price_list=(run.params.get("price_lists") or {}).get("selling")
			or frappe.db.get_single_value("Selling Settings", "selling_price_list")
			or "Standard Selling",
			buying_price_list=(run.params.get("price_lists") or {}).get("buying")
			or frappe.db.get_single_value("Buying Settings", "buying_price_list")
			or "Standard Buying",
			tax_registered=run.params.get("registration", "registered") == "registered",
			no_tax_category=run.params.get("no_tax_category"),
			locale=locale,
			**locale.writer_context(run, company),
			bank_account=(run.params.get("banking") or {}).get("bank_account", ""),
			bank_ledger=(run.params.get("banking") or {}).get("bank_ledger")
			or get_company_account(company, "default_bank_account"),
			cash_account=get_company_account(company, "default_cash_account"),
			accounts=(run.params.get("banking") or {}).get("accounts") or {},
		)

	def item_tax_template(self, rate) -> str:
		try:
			return self.tax_templates[float(rate)]
		except KeyError:
			frappe.throw(f"No Item Tax Template for {rate} in {self.company}")


def resolve(value, done: dict):
	"""Replace {"$ref": key} with the document name the key produced."""
	if isinstance(value, dict):
		if set(value) == {"$ref"}:
			return done[value["$ref"]]
		return frappe._dict({k: resolve(v, done) for k, v in value.items()})
	if isinstance(value, list):
		return [resolve(v, done) for v in value]
	return value


RETRIES = 8  # waits 2, 4, ... 128 s between attempts (about 4 minutes in all)


def is_transient(error: Exception) -> bool:
	"""Whether MariaDB aborted the transaction because of another connection.

	    1213  deadlock
	    1205  lock wait timeout
	    1020  "Record has changed since last read" (snapshot isolation)

	The same document usually succeeds when written again. Frappe raises these as
	QueryDeadlockError / QueryTimeoutError wrapping the driver's error, so the code is on
	the wrapped error, not on the wrapper.
	"""
	if isinstance(error, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
		return True
	seen = set()
	err: BaseException | None = error
	while err is not None and id(err) not in seen:
		seen.add(id(err))
		args = getattr(err, "args", ())
		if args and isinstance(args[0], int) and args[0] in (1020, 1205, 1213):
			return True
		err = args[0] if args and isinstance(args[0], BaseException) else err.__cause__
	return False


def connection_report() -> str:
	"""Other connections to this database, and what they are running.

	Recorded when a conflict outlasts every retry, to identify what keeps changing the rows.
	"""
	try:
		rows = frappe.db.sql(
			# without the PROCESS privilege this lists the site user's own connections,
			# which are the ones that matter: workers and scheduler use the same user
			"""select id, command, time, state, left(info, 200) query
			from information_schema.processlist
			where db = database() and id != connection_id()""",
			as_dict=True,
		)
	except Exception as e:
		return f"connection report unavailable: {e}"
	return "Other connections on this database:\n" + "\n".join(f"  {dict(r)}" for r in rows) if rows else "No other connections on this database"


class ApiWriter:
	"""Writes one document per transaction.

	Batched commits with savepoints did not survive MariaDB aborting a transaction
	when a background worker touched the same rows: the savepoint vanished
	with it. One document per commit costs little next to the ~0.2 s a document
	takes, keeps every committed document registered, and makes a retry safe.
	"""

	def __init__(self, run: Run, wctx: WriteContext, max_failures: int | None = None, log=print):
		self.run, self.wctx, self.log = run, wctx, log
		self.max_failures = max_failures
		self.stats: dict[str, float] = {"created": 0, "reused": 0, "failed": 0, "skipped": 0, "already": 0, "retried": 0, "transient": 0}

	def build(self, pd: PlannedDoc, done: dict):
		from erpnext_demo_gen.writers import builders

		for attempt in range(1, RETRIES + 1):
			try:
				return getattr(builders, pd.builder)(resolve(pd.params, done), self.wctx, pd)
			except Exception as e:
				frappe.db.rollback()
				frappe.local.message_log = []
				if attempt < RETRIES and is_transient(e):
					self.stats["retried"] += 1
					if attempt == 4:
						self.log(f"  {pd.key}: database conflict persists ({e.args[0] if e.args else e}); still retrying")
					time.sleep(2**attempt)
					continue
				if is_transient(e):
					e.demo_diagnostics = connection_report()  # pyrefly: ignore[missing-attribute]
				raise
		raise AssertionError("unreachable: the last attempt returns or raises")

	def execute(self, plan: list[PlannedDoc]):
		done = self.run.done_map()
		max_failures = self.max_failures if self.max_failures is not None else max(5, len(plan) // 50)
		from erpnext_demo_gen.progress import Progress

		started = time.monotonic()
		progress = Progress(sum(1 for pd in plan if pd.key not in done), self.log, "documents written")
		written = 0

		for pd in plan:
			if pd.key in done:
				self.stats["already"] += 1
				continue
			blocked = [k for k in pd.depends_on if k not in done]
			if blocked:
				self.run.record(pd.key, pd.doctype, None, "Skipped", f"depends on {', '.join(blocked)}")
				frappe.db.commit()
				self.stats["skipped"] += 1
				continue

			try:
				doc = self.build(pd, done)
			except Exception as e:
				self.run.record(
					pd.key,
					pd.doctype,
					None,
					"Failed",
					f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=4)}"
					+ (f"\n{e.demo_diagnostics}" if getattr(e, "demo_diagnostics", None) else ""),
				)
				frappe.db.commit()
				self.stats["failed"] += 1
				self.stats["transient"] += int(is_transient(e))
				self.log(f"  failed {pd.key}: {type(e).__name__}: {str(e)[:200]}")
				if self.stats["failed"] > max_failures:
					raise WriterAborted(
						f"{self.stats['failed']} documents failed (limit {max_failures}); see Demo Data Record errors"
					) from e
				continue

			state = (
				"Reused"
				if doc.flags.get("demo_reused")
				else {0: "Created", 1: "Submitted", 2: "Cancelled"}[doc.docstatus]
			)
			self.run.record(pd.key, doc.doctype, doc.name, state)
			frappe.db.commit()
			done[pd.key] = doc.name
			self.stats["reused" if state == "Reused" else "created"] += 1
			written += 1
			progress.update(written)

		frappe.db.commit()
		self.stats["seconds"] = round(time.monotonic() - started, 1)
		return self.stats
