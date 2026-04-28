{
    "name": "Tally Odoo Bridge",
    "version": "16.0.1.0.0",
    "summary": "Integrate Tally data with Odoo 16 for accounting and order visibility",
    "category": "Accounting",
    "author": "OpenAI Codex",
    "license": "LGPL-3",
    "depends": ["base", "contacts", "account", "purchase", "sale_management", "product"],
    "data": [
        "security/ir.model.access.csv",
        "data/ir_cron.xml",
        "views/tally_integration_views.xml",
    ],
    "application": True,
    "installable": True,
}
