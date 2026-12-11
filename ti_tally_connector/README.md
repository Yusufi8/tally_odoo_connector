# TI Tally Connector

Steps 0 and 1 of the Tally plan of 10 December 2026 (plan page `UMFVaHi1VDAomkvberUkFs`, decisions
D1–D13: all recommended). **Tally is only read** in these steps.

## What it does

| | |
|---|---|
| **Connection** (Tally > Settings > Connections) | One per Odoo company, tied to one Tally company by name and locked to Tally's company ID at the first contact. Test or real Tally. Paused in a copy of the database until switched on there (`data/neutralize.sql` too). |
| **How Odoo reaches Tally** | *Helper* (recommended): the **Tally Link** program on the accounts PC (`tally_link/`) takes Odoo's requests over JSON-RPC with its own login and API key and posts them to Tally on `localhost:9000`. *Direct*: Odoo posts to Tally's address itself. |
| **Change watch** | Every 5 minutes in office hours Odoo asks Tally for its last alteration numbers (one tiny reply) and reads only the purchase, payment and debit note vouchers changed since, in windows of 500 numbers (replies under about 1 MB). A nightly check lists Tally's voucher IDs: vouchers deleted in Tally are marked "Removed in Tally", missed ones are read again. |
| **Bills** | A Tally purchase voucher lands under **Bills (Tally)** on its order: by the TIPL PO number (Order No., narration or reference) or the P number. Without one: "To match", with a vendor-and-amount suggestion. A bill typed earlier with the same number is taken over, not doubled. |
| **Payments and debit notes** | Placed on the bill they name (Agst Ref): paid amount, date, bank ledger, cheque or UTR number. Part payments add up; the bill is Paid when settled. On-account payments wait in "To match". |
| **Rules** | Tally owns bills and payments: they are read-only in Odoo and never refused (a bill for an order the directors have not approved is recorded and flagged). Nothing is deleted across. No accounting entry is made in Odoo. |
| **My Tasks** | "Check the Tally bill" (buyer: the bill differs from what was received and not yet billed), "Booked in Tally before approval" (the directors the order waits for), "Match the Tally bill" / "Place the Tally payment" and "Removed in Tally" (accounts). "Record the bill from Tally" closes by itself when the bill arrives. |
| **Match lists** | Tally's vendor and customer ledgers against Odoo's partners (same GSTIN links by itself, same name waits for Confirm; nothing is created from Tally names). Tally's units, godowns, voucher types, tax and bank ledgers and stock items, for the next steps. |

## Set up

1. Install `ti_tally_connector` (depends on `ti_purchase_followup_tasks`; needs `ti_purchase_requisition`
   16.0.3.15.1 for the My Tasks cards of Tally vouchers).
2. Tally > Settings > Connections: create the connection (exact Tally company name, Read From date, helper or
   direct).
3. Helper: an Odoo login with only the group *Tally Link helper (technical login)* and an API key; on the
   Tally PC follow `tally_link/README.md`.
4. Press **Fetch from Tally now**, **Read vendors and customers** and **Read Tally's lists**; confirm the
   vendors in Tally > Match Lists > Vendors and Customers.

## Tests

`--test-tags /ti_tally_connector`: the XML layer (every fault of the first connector), the read flows
against a fake Tally (`tests/fake_tally.py`, which also runs as an HTTP server for the lab), and the helper.
Replies follow Tally's documented XML; switch on *Keep Tally's replies* on the test copy to save real
replies as files on each request, then add them to the tests.

Author: Yusuf Khan, T&I Projects Private Limited. License LGPL-3.
