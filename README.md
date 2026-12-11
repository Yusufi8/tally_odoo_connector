# Tally ↔ Odoo connector (T&I Projects)

`ti_tally_connector/` is the Odoo 16 module, with `tally_link/` the small helper that runs on the Tally PC and talks to
TallyPrime's XML server (port 9000) and to Odoo. Bills and payments booked in Tally appear on their purchase orders in
Odoo; vendors, items, purchase orders and receipt notes go from Odoo to Tally after accounts approve them. See
`ti_tally_connector/README.md` for what it does and how to set it up.

It replaces the first attempt, the modules `tally_odoo_bridge` and `tally_odoo_integration` (December 2026). They
are still in this repository's history: commit 5b52fe5.

Author: Yusuf Khan, T&I Projects Private Limited · LGPL-3
