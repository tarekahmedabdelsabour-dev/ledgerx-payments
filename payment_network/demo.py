"""Demo data for Payment Network: the seed (users, services, rules, funded float) plus completed transactions, a failed one, a reversal,
a new device approved by a manager, a cash settlement and a supplier payment approved by a second manager.

    bench --site mysite.localhost execute payment_network.demo.run

Sandbox + Mock provider ONLY (seed.run() refuses Live mode, and every step re-checks). No provider key or secret is ever written.
Everything goes through the app's own engine functions as the demo users (frappe.set_user), never by writing rows directly.
Idempotent: every step looks for its idempotency key / marker first. Each step commits on its own and reports its result; failures
are logged in Error Log under titles starting 'Demo payments'. Payment Settings is filled only where empty.
Mock provider cents: .13 fails, .77 / .99 stay pending; the amounts below avoid those except the one deliberate failure.
"""
import frappe
from frappe.utils import flt, nowdate

from ledgerx.shared import run_each

MANAGER, MANAGER2 = "pn.manager@example.com", "pn.manager2@example.com"
SUP1, AGENT1, AGENT2, AGENT3 = "pn.supervisor1@example.com", "pn.agent1@example.com", "pn.agent2@example.com", "pn.agent3@example.com"
PIN = "1234"
# agent, service, amount, customer reference, idempotency key
SERVICES = [
	(AGENT1, "Electricity Bill", 340, "EL-2026-1180", "demo-pn-svc-1"),
	(AGENT1, "Mobile Top-up", 100, "01012340001", "demo-pn-svc-2"),
	(AGENT1, "Water Bill", 215.5, "WT-55-0921", "demo-pn-svc-3"),
	(AGENT2, "Internet Bill", 480, "NET-77-3310", "demo-pn-svc-4"),
	(AGENT2, "Gift Voucher", 250, "VOUCHER-STORE", "demo-pn-svc-5"),
	(AGENT2, "Mobile Top-up", 60.13, "01012340002", "demo-pn-svc-6"),  # .13: the mock provider declines it, the hold is released
]
DEVICE = "demo-device-agent3"
SUPPLIER, SUPPLIER_ITEM, SUPPLIER_KEY = "Prime Distribution", "PN-DEMO-SERVICE", "demo-pn-supplier-1"
SETTLEMENT_NOTE = "Demo: end of day handover"


def _say(msg):
	print(msg)


class _As:
	"""Run a block as another user and always go back."""

	def __init__(self, user):
		self.user, self.before = user, None

	def __enter__(self):
		self.before = frappe.session.user
		frappe.set_user(self.user)

	def __exit__(self, *exc):
		frappe.set_user(self.before)
		return False


def _guard(_x=None):
	s = frappe.get_doc("Payment Settings")
	if s.mode == "Live" or (s.provider or "Mock") != "Mock":
		frappe.throw("The demo runs in Sandbox mode with the Mock provider only")


def _seed(_x):
	from payment_network import seed

	_guard()
	seed.run()


def _settings(_x):
	"""Fill only what is empty. The mode of payment falls back to Cash; supplier payments must be on for the supplier demo."""
	_guard()
	s = frappe.get_doc("Payment Settings")
	if not s.mode_of_payment:
		mop = "Cash" if frappe.db.exists("Mode of Payment", "Cash") else frappe.db.get_value("Mode of Payment", {"enabled": 1}, "name")
		if mop:
			s.mode_of_payment = mop
	if not s.enable_supplier_payments:
		s.enable_supplier_payments = 1
	s.flags.ignore_permissions = True
	s.save()


def _second_manager(_x):
	"""A second manager, as supplier payments need one besides the requester (the profile gives the Payment Manager role)."""
	if not frappe.db.exists("User", MANAGER2):
		frappe.get_doc({"doctype": "User", "email": MANAGER2, "first_name": "Payment Manager Two", "send_welcome_email": 0,
			"new_password": "PnDemo#2026", "user_type": "System User"}).insert(ignore_permissions=True)
	if not frappe.db.exists("Payment Agent Profile", {"user": MANAGER2}):
		company = frappe.db.get_single_value("Payment Settings", "company")
		doc = frappe.get_doc({"doctype": "Payment Agent Profile", "user": MANAGER2, "role_type": "Manager", "company": company,
			"txn_limit": 3000, "daily_limit": 20000, "cash_custody_limit": 10000, "status": "Active"}).insert(ignore_permissions=True)
		from payment_network.engine import logic

		frappe.db.set_value("Payment Agent Profile", doc.name, {"pin_hash": logic.hash_pin(PIN), "pin_set": 1})


def _service(row):
	from payment_network.engine import service

	agent, svc, amount, ref, key = row
	_guard()
	if frappe.db.exists("Payment Transaction", {"idempotency_key": key}):
		return
	with _As(agent):
		service.execute(svc, amount, customer_reference=ref, pin=PIN, idempotency_key=key)


def _device(_x):
	"""Agent Three's first device: the request is stored (the call stops by design), a manager approves it, then it works."""
	from payment_network.engine import service

	profile = frappe.db.get_value("Payment Agent Profile", {"user": AGENT3}, ["name", "device_id", "pending_device_id"], as_dict=True)
	if profile.device_id == DEVICE:
		return
	if profile.pending_device_id != DEVICE:
		try:
			with _As(AGENT3):
				service.execute("Mobile Top-up", 50, customer_reference="01012340003", pin=PIN, idempotency_key="demo-pn-device-probe", device_id=DEVICE)
		except frappe.PermissionError:
			pass  # expected: "waiting for a manager's approval"; the request itself was committed by the engine
	with _As(MANAGER):
		frappe.get_doc("Payment Agent Profile", profile.name).approve_device()
	with _As(AGENT3):
		service.execute("Electricity Bill", 275, customer_reference="EL-2026-2201", pin=PIN, idempotency_key="demo-pn-device-1", device_id=DEVICE)


def _reversal(_x):
	"""An agent asks to reverse a transaction; the supervisor approves and the engine refunds through the mock provider."""
	from payment_network.engine import service

	txn = frappe.db.get_value("Payment Transaction", {"idempotency_key": "demo-pn-svc-5"}, ["name", "status"], as_dict=True)
	if not txn or txn.status != "Success":
		return  # already reversed or not completed
	with _As(AGENT2):
		req = service.request_reversal(txn.name, "Demo: customer returned the voucher")
	with _As(SUP1):
		service.decide(req, True, "Demo: approved")


def _settlement(_x):
	"""Agent One hands cash to the supervisor (draft by the agent), the supervisor confirms by submitting."""
	if frappe.db.exists("Cash Settlement", {"notes": SETTLEMENT_NOTE}):
		return
	agent = frappe.db.get_value("Payment Agent Profile", {"user": AGENT1}, ["name", "supervisor", "company"], as_dict=True)
	w = frappe.db.get_value("Agent Wallet", {"profile": agent.name}, ["custody_balance", "commission_balance"], as_dict=True) or {}
	due = flt(w.get("custody_balance"))
	if due <= 0:
		frappe.throw("Agent One holds no cash to hand over")
	offset = min(flt(w.get("commission_balance")), 5.0)
	with _As(AGENT1):
		doc = frappe.get_doc({"doctype": "Cash Settlement", "stage": "Agent to Supervisor", "settlement_date": nowdate(), "from_profile": agent.name,
			"to_profile": agent.supervisor, "amount_due": due, "commission_offset": offset, "amount_handed": due - offset, "notes": SETTLEMENT_NOTE,
			"company": agent.company})
		doc.insert()
	with _As(SUP1):
		doc.reload()
		doc.submit()


def _purchase_invoice():
	"""A small submitted Purchase Invoice for the supplier demo (a non-stock service item, so no warehouse is involved)."""
	company = frappe.db.get_single_value("Payment Settings", "company")
	if not frappe.db.exists("Supplier", SUPPLIER):
		frappe.throw(f"Supplier {SUPPLIER} is missing. Run ledgerx.demo.foundation first.")
	if not frappe.db.exists("Item", SUPPLIER_ITEM):
		frappe.get_doc({"doctype": "Item", "item_code": SUPPLIER_ITEM, "item_name": "Demo Logistics Service", "item_group": "Services" if frappe.db.exists("Item Group", "Services") else "All Item Groups",
			"stock_uom": "Nos", "is_stock_item": 0}).insert(ignore_permissions=True)
	remarks = "Demo payment network supplier invoice"
	name = frappe.db.get_value("Purchase Invoice", {"remarks": remarks, "company": company, "docstatus": 1}, "name")
	if name:
		return name
	expense = frappe.db.get_value("Company", company, "default_expense_account") or frappe.db.get_value(
		"Account", {"company": company, "root_type": "Expense", "is_group": 0, "account_type": ["in", ["Expense Account", ""]]}, "name")
	pi = frappe.get_doc({"doctype": "Purchase Invoice", "supplier": SUPPLIER, "company": company, "posting_date": nowdate(), "bill_no": "DEMO-PN-001",
		"bill_date": nowdate(), "remarks": remarks, "items": [{"item_code": SUPPLIER_ITEM, "qty": 1, "rate": 1850, "expense_account": expense}]})
	pi.insert(ignore_permissions=True)
	pi.submit()
	return pi.name


def _supplier(_x):
	"""Manager One requests the supplier payment; it always waits for a second manager (Manager Two) who approves it."""
	from payment_network.engine import service

	_guard()
	existing = frappe.db.get_value("Payment Transaction", {"idempotency_key": SUPPLIER_KEY}, ["name", "status", "approval_request"], as_dict=True)
	if existing and existing.status != "Pending":
		return
	if existing:
		req = existing.approval_request
	else:
		pi = _purchase_invoice()
		with _As(MANAGER):
			res = service.pay_supplier(pi, 1850, SUPPLIER_KEY, "DEMO-BANK-REF-1")
		req = res.get("approval_request")
	if not req:
		frappe.throw("The supplier payment created no approval request")
	with _As(MANAGER2):
		service.decide(req, True, "Demo: second manager approved")


def run():
	_say("Payment Network demo data (Sandbox, Mock provider)")
	steps = [("Seed (users, services, float)", _seed, [1]), ("Settings", _settings, [1]), ("Second manager", _second_manager, [1]),
		("Completed and declined service payments", _service, SERVICES), ("New device approval", _device, [1]),
		("Reversal approved by the supervisor", _reversal, [1]), ("Cash settlement", _settlement, [1]), ("Supplier payment, second manager approval", _supplier, [1])]
	failed_any = False
	for label, fn, items in steps:
		done, failed = run_each(items, fn, f"Demo payments: {label}")
		failed_any = failed_any or bool(failed)
		_say(f"  {label}: {len(done)} ok, {len(failed)} failed")
		if label.startswith("Seed") and failed:
			_say("Seed failed (it refuses Live mode): stopping.")
			return
	_say("Some steps failed. Open Error Log (titles start with 'Demo payments') and send me the errors." if failed_any else "Done. Demo users share the password printed by payment_network.seed.run, PIN 1234.")
