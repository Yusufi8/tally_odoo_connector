# Tally Odoo Bridge for Odoo 16

This addon provides a practical Odoo 16 integration base for Tally using the Tally XML/HTTP gateway.

## What this version covers

- Company master import from Tally into `tally.company.snapshot`
- Configurable field mapping records in `tally.field.map`
- Ledger import into `tally.ledger.snapshot`
- Vendor and customer partner sync through Tally ledgers
- Ledger-to-account and ledger-to-partner mapping in `tally.ledger.map`
- Trial balance import into `tally.trial.balance.line`
- Balance sheet view data derived from imported ledgers in `tally.balance.sheet.line`
- Voucher import into `tally.journal.entry`
- Direct draft `account.move` creation from imported Tally vouchers
- Purchase order and sale order import into `tally.order.sync`
- Optional draft `purchase.order` and `sale.order` creation in Odoo
- Bi-directional sync for vendors, sale orders, and purchase orders
- Scheduled sync through `ir.cron`
- Sync history and operational logs in `tally.sync.log`

## Installation

1. Copy `tally_odoo_bridge` into your Odoo 16 custom addons directory.
2. Restart Odoo.
3. Update the app list.
4. Install **Tally Odoo Bridge**.
5. Open **Tally Integration > Connections** and create a connection record.

## Recommended configuration

- Set the Tally host and port. Default is `127.0.0.1:9000`.
- Set the exact Tally company name when your gateway exposes multiple companies.
- Set the Odoo company that should own imported accounting data.
- Configure:
  - `Accounting Journal`
  - `Suspense Account`
  - `Create Account Moves`
  - `Enable Outbound Sync`
  - `Auto Sync Enabled`
- Review `Field Maps` and `Ledger Maps` after the first sync.

## Scheduled sync

- The module installs a shared cron job named `Tally Bridge Scheduled Sync`.
- Each active connection record has its own `Sync Interval Minutes`.
- The cron job runs every 30 minutes and skips instances that are not yet due.

## Tally prerequisites

- Tally XML/HTTP gateway must be enabled.
- The target company must be accessible from the gateway endpoint.
- Imported and exported ledger or voucher fields can vary based on Tally customization.

## Important notes

- Direct `account.move` creation depends on usable ledger mappings or a configured suspense account.
- Bi-directional order sync sends purchase orders and sale orders as Tally vouchers using `Purchase Order` and `Sales Order` voucher types.
- Product matching uses Odoo product names unless you extend the module with SKU or item-code mapping.
- Tally XML structures vary across deployments, so you may still need to adjust fetch fields for your exact environment.
