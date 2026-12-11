{
    'name': 'TI Tally Connector',
    'version': '16.0.1.1.1',
    'category': 'Accounting',
    'summary': 'Tally and Odoo as one mirror: purchase bills and payments booked in Tally appear on their '
               'purchase orders in Odoo (steps 0 and 1 of plan UMFVaHi1VDAomkvberUkFs)',
    'description': """
TI Tally Connector
==================
Steps 0 and 1 of the Tally plan of 10 December 2026 (D1-D13: all recommended). Tally is only read.

- A connection per Odoo company to one Tally company, locked to Tally's company ID.
- The "Tally Link" helper on the accounts PC (folder tally_link) carries Odoo's requests to TallyPrime's
  XML server on the same PC and brings the replies back; or Odoo calls Tally directly (setting).
- Every 5 minutes Odoo asks Tally whether anything changed and reads only the changed purchase, payment
  and debit note vouchers; a nightly check finds vouchers deleted in Tally.
- Purchase bills appear under Bills (Tally) on their order (by the TIPL PO number, else to match);
  payments mark them paid with the bank and the cheque or UTR number; debit notes reduce what is to pay.
- My Tasks: "Check the bill" (buyer), "Booked in Tally before approval" (directors), "Match the Tally
  bill" and "Removed in Tally" (accounts).
- Match lists: Tally's vendor and customer ledgers against Odoo's partners (GSTIN, then name), and
  Tally's units, godowns, voucher types, tax and bank ledgers and stock items, for the next steps.
    """,
    'author': 'Yusuf Khan, T&I Projects Private Limited',
    'maintainer': 'Yusuf Khan',
    'website': 'https://www.tiglobal.com',
    'license': 'LGPL-3',
    'depends': ['ti_purchase_followup_tasks'],
    'data': [
        'security/security.xml',
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'views/tally_connection_views.xml',
        'views/tally_voucher_views.xml',
        'views/tally_ledger_views.xml',
        'views/tally_master_views.xml',
        'views/tally_job_views.xml',
        'views/tally_outbox_views.xml',
        'views/purchase_bill_views.xml',
        'views/menus.xml',
    ],
    'installable': True,
    'application': True,
}
