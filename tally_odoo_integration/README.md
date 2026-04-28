# Tally–Odoo 16 Integration Module

## Overview

This module provides **bidirectional synchronization** between **Odoo 16** and **Tally ERP** (Tally Prime / Tally ERP 9) using Tally's built-in XML Gateway HTTP API.

---

## Features

| Direction | What Syncs |
|-----------|-----------|
| Odoo → Tally | Vendors (as Sundry Creditors ledgers) |
| Odoo → Tally | Customers (as Sundry Debtors ledgers) |
| Odoo → Tally | Journal Entries (as Tally Vouchers) |
| Odoo → Tally | Purchase Orders (as Purchase Order vouchers) |
| Odoo → Tally | Sale Orders (as Sales Order vouchers) |
| Tally → Odoo | Balance Sheet |
| Tally → Odoo | Trial Balance |
| Tally → Odoo | Ledger Statements |

---

## Requirements

### Odoo Side
- Odoo 16 Community or Enterprise
- Python package: `requests` (`pip install requests`)
- Modules: `account`, `purchase`, `sale`, `contacts`

### Tally Side
- Tally Prime or Tally ERP 9
- **Tally XML Server must be enabled:**
  1. Open Tally → Gateway of Tally
  2. Press **F12** → Advanced Configuration
  3. Set **Enable XML Server** = Yes
  4. Set **Port Number** = 9000 (default)

---

## Installation

1. Copy `tally_odoo_integration/` into your Odoo `addons/` path
2. Install the `requests` library:
   ```bash
   pip install requests
   ```
3. Restart Odoo server
4. Go to **Settings → Apps**, search "Tally Integration", click **Install**

---

## Configuration

### Step 1 — Add Tally Server
Go to **Tally Integration → Configuration → Tally Servers** → Create:

| Field | Description |
|-------|-------------|
| Host | IP of machine running Tally (e.g. `192.168.1.10` or `localhost`) |
| Port | Tally XML server port (default `9000`) |
| Tally Company Name | Exact company name as in Tally (case-sensitive) |
| Tally Version | Tally Prime or Tally ERP 9 |
| Is Default | Tick for the primary config |

Click **Test Connection** to verify.

### Step 2 — Ledger Group Mapping
Under the same config, set:
- **Vendor Ledger Group** → `Sundry Creditors` (default)
- **Customer Ledger Group** → `Sundry Debtors` (default)

### Step 3 — Enable Auto Sync (Optional)
- Tick **Enable Auto Sync** and choose interval (Hourly / Daily / Weekly)
- Activate the cron jobs in **Settings → Technical → Scheduled Actions**

---

## Usage

### Manual Sync Wizard
**Tally Integration → Sync → Run Sync Wizard**

Choose from:
- Push Vendors to Tally
- Push Customers to Tally
- Push All Vendors & Customers
- Push Journal Entries to Tally
- Push Purchase Orders to Tally
- Push Sale Orders to Tally
- Full Push (all record types)
- Fetch Trial Balance from Tally
- Fetch Balance Sheet from Tally
- Fetch Ledger Statement from Tally

### Sync Individual Records
- **Partners**: Open any Vendor/Customer → Tally Integration tab → **Sync to Tally Now**
- **Journal Entries**: Open any posted journal → click **Sync to Tally** button
- **Purchase Orders**: Select POs in list → Action → Sync to Tally
- **Sale Orders**: Select SOs in list → Action → Sync to Tally

### View Tally Reports
**Tally Integration → Tally Reports** → Create new report, select type and dates → **Fetch from Tally**

### Sync Logs
**Tally Integration → Sync → Sync Logs** — view every sync run with success/failure details per record.

---

## REST API Endpoints

These endpoints allow external tools or middleware to access Odoo data in JSON format:

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/tally/api/v1/ping` | Health check |
| GET | `/tally/api/v1/partners?partner_type=vendor\|customer\|all` | List partners |
| GET | `/tally/api/v1/journals?date_from=&date_to=&only_unsynced=true` | List journal entries |
| GET | `/tally/api/v1/purchase_orders?date_from=&date_to=&only_unsynced=true` | List POs |
| GET | `/tally/api/v1/sale_orders?date_from=&date_to=&only_unsynced=true` | List SOs |
| POST | `/tally/api/v1/webhook/sync_ack` | Tally acknowledges sync (marks records synced) |
| POST | `/tally/api/v1/webhook/tally_xml?report_type=&to_date=` | Push Tally XML report to Odoo |

---

## How Tally XML API Works

Tally exposes an HTTP server (port 9000) that:
- Accepts **POST** requests with XML body
- Uses **TDL (Tally Definition Language)** for data queries
- Responds with XML data

This module sends correctly formatted XML envelopes to create/update Tally records and fetch reports.

**Voucher type mapping:**

| Odoo Journal Type | Tally Voucher Type |
|-------------------|--------------------|
| Sale | Sales |
| Purchase | Purchase |
| Cash / Bank | Payment |
| General | Journal |

---

## Scheduled Cron Jobs

All crons are installed **inactive** by default. Activate them in **Settings → Technical → Scheduled Actions**:

| Cron | Default Interval |
|------|-----------------|
| Tally: Sync Vendors & Customers | Daily |
| Tally: Sync Journal Entries | Daily |
| Tally: Sync Purchase Orders | Daily |
| Tally: Sync Sale Orders | Daily |

---

## Troubleshooting

**Connection Failed**
- Check Tally is running and XML server is enabled (F12 in Tally)
- Check firewall allows port 9000
- Verify host IP is reachable from Odoo server

**"LINEERROR" in Tally Response**
- Usually means ledger/group name doesn't exist in Tally
- Verify `Tally Company Name` matches exactly (case-sensitive)
- Ensure ledger groups (Sundry Creditors/Debtors) exist in Tally

**Records Not Syncing**
- Check `Sync to Tally` is ticked on the record
- Check Sync Status column in list views
- Review Sync Logs for detailed error messages

---

## Security Groups

| Group | Permissions |
|-------|-------------|
| Tally Integration / User | View reports, run sync wizard, view logs |
| Tally Integration / Manager | Full access including server configuration |
