# -*- coding: utf-8 -*-
{
    'name': 'Tally Integration',
    'version': '16.0.1.0.0',
    'category': 'Accounting/Accounting',
    'summary': 'Bidirectional sync between Odoo 16 and Tally ERP',
    'description': """
Tally Odoo Integration
======================
This module enables seamless integration between Odoo 16 and Tally ERP.

Features:
---------
* Sync Vendors & Customers (Companies) to/from Tally Ledgers
* Export Journal Entries to Tally Vouchers
* Sync Purchase Orders to Tally
* Sync Sales Orders to Tally
* Import Balance Sheet from Tally
* Import Trial Balance from Tally
* Import Ledger Reports from Tally
* Scheduled automatic sync
* Manual sync wizard
* Sync status tracking & logs
    """,
    'author': 'Yusuf Khan',
    'website': 'https://tiglobal.com/',
    'depends': [
        'base',
        'account',
        'purchase',
        'sale',
        'contacts',
    ],
    'data': [
        'security/ir.model.access.csv',
        'security/tally_security.xml',
        'data/tally_cron.xml',
        'views/tally_config_views.xml',
        'views/tally_sync_log_views.xml',
        'views/res_partner_views.xml',
        'views/account_move_views.xml',
        'views/tally_report_views.xml',
        'views/menu_views.xml',
        'wizard/tally_sync_wizard_views.xml',
    ],
    'assets': {
        'web.assets_backend': [],
    },
    'images': ['static/description/icon.png'],
    'license': 'LGPL-3',
    'installable': True,
    'auto_install': False,
    'application': True,
}
