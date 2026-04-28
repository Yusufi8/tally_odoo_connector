from datetime import datetime, timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .tally_client import TallyXMLClient, child_text, iter_children, parse_decimal


TALLY_COMPANY_FIELDS = [
    "NAME",
    "MAILINGNAME",
    "ADDRESS.LIST",
    "PINCODE",
    "STATENAME",
    "COUNTRYNAME",
    "PHONENUMBER",
    "MOBILE",
    "EMAIL",
    "INCOMETAXNUMBER",
    "GSTNUMBER",
]

TALLY_LEDGER_FIELDS = [
    "NAME",
    "PARENT",
    "OPENINGBALANCE",
    "CLOSINGBALANCE",
    "MASTERID",
    "PARTYGSTIN",
    "LEDGERPHONE",
    "LEDGERMOBILE",
    "EMAIL",
    "MAILINGNAME",
    "ADDRESS.LIST",
    "PINCODE",
    "STATENAME",
    "COUNTRYNAME",
]

TALLY_VOUCHER_FIELDS = [
    "DATE",
    "VOUCHERTYPENAME",
    "VOUCHERNUMBER",
    "PARTYLEDGERNAME",
    "NARRATION",
    "AMOUNT",
    "MASTERID",
    "ALLLEDGERENTRIES.LIST",
    "ALLINVENTORYENTRIES.LIST",
    "BASICORDERREF",
]

ASSET_GROUP_KEYWORDS = ("ASSET", "BANK", "CASH", "DEBTOR", "RECEIVABLE", "STOCK", "FIXED")
LIABILITY_GROUP_KEYWORDS = ("LIABILIT", "CREDITOR", "PAYABLE", "CAPITAL", "LOAN", "DUTIES", "TAX")


class TallyIntegrationInstance(models.Model):
    _name = "tally.integration.instance"
    _description = "Tally Integration Instance"
    _order = "name"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    host = fields.Char(required=True, default="127.0.0.1")
    port = fields.Integer(required=True, default=9000)
    company_name = fields.Char(
        string="Tally Company",
        help="Exact company name from Tally when the gateway serves multiple companies.",
    )
    timeout = fields.Integer(default=30)
    auto_create_partners = fields.Boolean(default=True)
    auto_create_products = fields.Boolean(default=True)
    import_orders_to_odoo = fields.Boolean(default=True)
    create_account_moves = fields.Boolean(
        default=True,
        help="Create draft journal entries in Odoo for non-order vouchers imported from Tally.",
    )
    enable_outbound_sync = fields.Boolean(
        default=True,
        help="Allow vendor, purchase order, and sale order export from Odoo back to Tally.",
    )
    auto_sync_enabled = fields.Boolean(
        default=True,
        help="The shared cron job will process active instances with this option enabled.",
    )
    sync_interval_minutes = fields.Integer(default=30)
    company_id = fields.Many2one(
        "res.company",
        default=lambda self: self.env.company,
        required=True,
    )
    accounting_journal_id = fields.Many2one(
        "account.journal",
        domain="[('company_id', '=', company_id), ('type', '=', 'general')]",
        help="Used for imported vouchers that become account moves.",
    )
    suspense_account_id = fields.Many2one(
        "account.account",
        domain="[('company_id', '=', company_id), ('deprecated', '=', False)]",
        help="Fallback balancing account when a Tally ledger cannot be mapped directly.",
    )
    default_sale_journal_id = fields.Many2one(
        "account.journal",
        domain="[('company_id', '=', company_id), ('type', '=', 'sale')]",
    )
    default_purchase_journal_id = fields.Many2one(
        "account.journal",
        domain="[('company_id', '=', company_id), ('type', '=', 'purchase')]",
    )
    last_sync_at = fields.Datetime(readonly=True)
    last_message = fields.Text(readonly=True)
    last_vendor_push_at = fields.Datetime(readonly=True)
    last_sale_push_at = fields.Datetime(readonly=True)
    last_purchase_push_at = fields.Datetime(readonly=True)
    company_snapshot_ids = fields.One2many("tally.company.snapshot", "instance_id")
    field_map_ids = fields.One2many("tally.field.map", "instance_id")
    ledger_map_ids = fields.One2many("tally.ledger.map", "instance_id")
    ledger_snapshot_ids = fields.One2many("tally.ledger.snapshot", "instance_id")
    trial_balance_line_ids = fields.One2many("tally.trial.balance.line", "instance_id")
    balance_sheet_line_ids = fields.One2many("tally.balance.sheet.line", "instance_id")
    journal_entry_ids = fields.One2many("tally.journal.entry", "instance_id")
    order_sync_ids = fields.One2many("tally.order.sync", "instance_id")
    sync_log_ids = fields.One2many("tally.sync.log", "instance_id")

    def _get_client(self):
        self.ensure_one()
        return TallyXMLClient(
            host=self.host,
            port=self.port,
            company_name=self.company_name,
            timeout=self.timeout,
        )

    def _set_status(self, message, level="info"):
        self.ensure_one()
        self.write({"last_message": message, "last_sync_at": fields.Datetime.now()})
        self.env["tally.sync.log"].create(
            {
                "instance_id": self.id,
                "level": level,
                "message": message,
            }
        )

    def _ensure_default_field_maps(self):
        self.ensure_one()
        FieldMap = self.env["tally.field.map"]
        defaults = [
            ("company", "NAME", "res.company.name", "inbound"),
            ("company", "EMAIL", "res.company.email", "inbound"),
            ("company", "PHONENUMBER", "res.company.phone", "inbound"),
            ("company", "MOBILE", "res.company.mobile", "inbound"),
            ("company", "GSTNUMBER", "res.company.vat", "inbound"),
            ("ledger", "NAME", "res.partner.name", "both"),
            ("ledger", "PARTYGSTIN", "res.partner.vat", "both"),
            ("ledger", "EMAIL", "res.partner.email", "both"),
            ("ledger", "LEDGERPHONE", "res.partner.phone", "both"),
            ("ledger", "LEDGERMOBILE", "res.partner.mobile", "both"),
            ("voucher", "VOUCHERNUMBER", "account.move.ref", "inbound"),
            ("voucher", "NARRATION", "account.move.narration", "inbound"),
            ("order", "VOUCHERNUMBER", "sale.order.client_order_ref", "both"),
            ("order", "PARTYLEDGERNAME", "sale.order.partner_id", "both"),
        ]
        for target_model, tally_field, odoo_field, direction in defaults:
            exists = FieldMap.search(
                [
                    ("instance_id", "=", self.id),
                    ("target_model", "=", target_model),
                    ("tally_field", "=", tally_field),
                    ("odoo_field", "=", odoo_field),
                ],
                limit=1,
            )
            if not exists:
                FieldMap.create(
                    {
                        "instance_id": self.id,
                        "target_model": target_model,
                        "tally_field": tally_field,
                        "odoo_field": odoo_field,
                        "direction": direction,
                    }
                )

    def action_test_connection(self):
        for instance in self:
            instance._ensure_default_field_maps()
            client = instance._get_client()
            response = client.export_collection(
                collection_name="OdooCompanyProbe",
                object_type="Company",
                fetch_fields=["NAME"],
            )
            records = client.parse_response(response)
            company_names = [child_text(node, "NAME") for node in records if child_text(node, "NAME")]
            message = _("Connection successful.")
            if company_names:
                message = _("Connection successful. Companies found: %s") % ", ".join(company_names[:10])
            instance._set_status(message)
        return True

    def action_sync_all(self):
        for instance in self:
            instance._ensure_default_field_maps()
            instance._sync_companies()
            instance._sync_ledgers()
            instance._sync_trial_balance()
            instance._sync_balance_sheet()
            instance._sync_journals()
            instance._sync_orders()
            if instance.enable_outbound_sync:
                instance._push_vendors()
                instance._push_sale_orders()
                instance._push_purchase_orders()
            instance._set_status(_("Full synchronization completed successfully."))
        return True

    def action_sync_companies(self):
        for instance in self:
            instance._ensure_default_field_maps()
            instance._sync_companies()
        return True

    def action_import_partners_and_ledgers(self):
        for instance in self:
            instance._ensure_default_field_maps()
            instance._sync_ledgers()
        return True

    def action_import_trial_balance(self):
        for instance in self:
            instance._sync_trial_balance()
        return True

    def action_import_balance_sheet(self):
        for instance in self:
            instance._sync_balance_sheet()
        return True

    def action_import_journals(self):
        for instance in self:
            instance._sync_journals()
        return True

    def action_import_orders(self):
        for instance in self:
            instance._sync_orders()
        return True

    def action_push_vendors(self):
        for instance in self:
            instance._push_vendors()
        return True

    def action_push_sale_orders(self):
        for instance in self:
            instance._push_sale_orders()
        return True

    def action_push_purchase_orders(self):
        for instance in self:
            instance._push_purchase_orders()
        return True

    def _sync_companies(self):
        self.ensure_one()
        client = self._get_client()
        response = client.export_collection(
            collection_name="OdooCompanyCollection",
            object_type="Company",
            fetch_fields=TALLY_COMPANY_FIELDS,
        )
        records = client.parse_response(response)
        CompanySnapshot = self.env["tally.company.snapshot"]
        synced = 0
        for node in records:
            name = child_text(node, "NAME")
            if not name:
                continue
            values = {
                "instance_id": self.id,
                "name": name,
                "mailing_name": child_text(node, "MAILINGNAME"),
                "address": self._join_address(node),
                "state_name": child_text(node, "STATENAME"),
                "country_name": child_text(node, "COUNTRYNAME"),
                "pincode": child_text(node, "PINCODE"),
                "phone": child_text(node, "PHONENUMBER"),
                "mobile": child_text(node, "MOBILE"),
                "email": child_text(node, "EMAIL"),
                "gst_number": child_text(node, "GSTNUMBER"),
                "income_tax_number": child_text(node, "INCOMETAXNUMBER"),
            }
            snapshot = CompanySnapshot.search(
                [("instance_id", "=", self.id), ("name", "=", name)],
                limit=1,
            )
            if snapshot:
                snapshot.write(values)
            else:
                snapshot = CompanySnapshot.create(values)
            if self.company_id and (self.company_name == name or not self.company_name):
                company_vals = self._company_snapshot_to_company_vals(snapshot)
                self.company_id.write(company_vals)
            synced += 1
        self._set_status(_("Company records synchronized: %s") % synced)

    def _ledger_to_partner_vals(self, ledger_name, group_name, xml_node):
        is_vendor = "CREDITOR" in (group_name or "").upper()
        is_customer = "DEBTOR" in (group_name or "").upper()
        return {
            "name": ledger_name,
            "supplier_rank": 1 if is_vendor else 0,
            "customer_rank": 1 if is_customer else 0,
            "vat": child_text(xml_node, "PARTYGSTIN", "GSTIN"),
            "phone": child_text(xml_node, "LEDGERPHONE"),
            "mobile": child_text(xml_node, "LEDGERMOBILE"),
            "email": child_text(xml_node, "EMAIL"),
            "street": self._join_address(xml_node),
            "zip": child_text(xml_node, "PINCODE"),
            "city": child_text(xml_node, "STATENAME"),
            "country_id": self._find_country(child_text(xml_node, "COUNTRYNAME")).id or False,
        }

    def _upsert_partner_from_ledger(self, ledger_name, group_name, xml_node):
        self.ensure_one()
        partner = self.env["res.partner"].search(
            [("name", "=", ledger_name), ("company_id", "in", [False, self.company_id.id])],
            limit=1,
        )
        values = self._ledger_to_partner_vals(ledger_name, group_name, xml_node)
        values["company_id"] = False
        if partner:
            partner.write(values)
            return partner
        if not self.auto_create_partners:
            return self.env["res.partner"]
        return self.env["res.partner"].create(values)

    def _ensure_ledger_map(self, ledger_name, group_name="", partner=None):
        self.ensure_one()
        LedgerMap = self.env["tally.ledger.map"]
        ledger_map = LedgerMap.search(
            [("instance_id", "=", self.id), ("tally_name", "=", ledger_name)],
            limit=1,
        )
        role = "vendor" if "CREDITOR" in (group_name or "").upper() else "customer" if "DEBTOR" in (group_name or "").upper() else "general"
        if ledger_map:
            vals = {"last_seen_at": fields.Datetime.now(), "partner_role": role}
            if partner:
                vals["partner_id"] = partner.id
            ledger_map.write(vals)
            return ledger_map
        return LedgerMap.create(
            {
                "instance_id": self.id,
                "tally_name": ledger_name,
                "partner_id": partner.id if partner else False,
                "partner_role": role,
                "last_seen_at": fields.Datetime.now(),
            }
        )

    def _sync_ledgers(self):
        self.ensure_one()
        client = self._get_client()
        response = client.export_collection(
            collection_name="OdooLedgerCollection",
            object_type="Ledger",
            fetch_fields=TALLY_LEDGER_FIELDS,
        )
        records = client.parse_response(response)
        LedgerSnapshot = self.env["tally.ledger.snapshot"]
        synced = 0
        for node in records:
            ledger_name = child_text(node, "NAME")
            if not ledger_name:
                continue
            group_name = child_text(node, "PARENT")
            values = {
                "instance_id": self.id,
                "name": ledger_name,
                "group_name": group_name,
                "opening_balance": float(parse_decimal(child_text(node, "OPENINGBALANCE"))),
                "closing_balance": float(parse_decimal(child_text(node, "CLOSINGBALANCE"))),
                "tally_master_id": child_text(node, "MASTERID"),
                "gstin": child_text(node, "PARTYGSTIN"),
                "phone": child_text(node, "LEDGERPHONE"),
                "mobile": child_text(node, "LEDGERMOBILE"),
                "email": child_text(node, "EMAIL"),
                "address": self._join_address(node),
                "state_name": child_text(node, "STATENAME"),
                "country_name": child_text(node, "COUNTRYNAME"),
                "pincode": child_text(node, "PINCODE"),
            }
            existing = LedgerSnapshot.search(
                [("instance_id", "=", self.id), ("name", "=", ledger_name)],
                limit=1,
            )
            if existing:
                existing.write(values)
                snapshot = existing
            else:
                snapshot = LedgerSnapshot.create(values)
            partner = self.env["res.partner"]
            if "CREDITOR" in group_name.upper() or "DEBTOR" in group_name.upper():
                partner = self._upsert_partner_from_ledger(ledger_name, group_name, node)
            ledger_map = self._ensure_ledger_map(ledger_name, group_name, partner=partner if partner else False)
            snapshot.ledger_map_id = ledger_map.id
            synced += 1
        self._set_status(_("Ledgers and vendors/customers synchronized: %s") % synced)

    def _sync_trial_balance(self):
        self.ensure_one()
        client = self._get_client()
        response = client.export_collection(
            collection_name="OdooTrialBalanceCollection",
            object_type="Ledger",
            fetch_fields=["NAME", "PARENT", "CLOSINGBALANCE"],
        )
        records = client.parse_response(response)
        TrialBalance = self.env["tally.trial.balance.line"]
        TrialBalance.search([("instance_id", "=", self.id)]).unlink()
        count = 0
        for node in records:
            amount = parse_decimal(child_text(node, "CLOSINGBALANCE"))
            TrialBalance.create(
                {
                    "instance_id": self.id,
                    "name": child_text(node, "NAME"),
                    "group_name": child_text(node, "PARENT"),
                    "balance": float(amount),
                    "debit": float(abs(amount)) if amount > 0 else 0.0,
                    "credit": float(abs(amount)) if amount < 0 else 0.0,
                }
            )
            count += 1
        self._set_status(_("Trial balance lines synchronized: %s") % count)

    def _sync_balance_sheet(self):
        self.ensure_one()
        BalanceSheet = self.env["tally.balance.sheet.line"]
        BalanceSheet.search([("instance_id", "=", self.id)]).unlink()
        count = 0
        for ledger in self.ledger_snapshot_ids:
            group = (ledger.group_name or "").upper()
            section = "asset" if any(word in group for word in ASSET_GROUP_KEYWORDS) else "liability"
            if not any(word in group for word in ASSET_GROUP_KEYWORDS + LIABILITY_GROUP_KEYWORDS):
                section = "asset" if ledger.closing_balance >= 0 else "liability"
            BalanceSheet.create(
                {
                    "instance_id": self.id,
                    "name": ledger.name,
                    "group_name": ledger.group_name,
                    "section": section,
                    "amount": ledger.closing_balance,
                }
            )
            count += 1
        self._set_status(_("Balance sheet lines refreshed: %s") % count)

    def _sync_journals(self):
        self.ensure_one()
        client = self._get_client()
        response = client.export_collection(
            collection_name="OdooVoucherCollection",
            object_type="Voucher",
            fetch_fields=TALLY_VOUCHER_FIELDS,
        )
        records = client.parse_response(response)
        JournalEntry = self.env["tally.journal.entry"]
        synced = 0
        for node in records:
            voucher_type = child_text(node, "VOUCHERTYPENAME")
            if voucher_type in ("Purchase Order", "Sales Order"):
                continue
            voucher_number = child_text(node, "VOUCHERNUMBER") or child_text(node, "MASTERID")
            if not voucher_number:
                continue
            values = {
                "instance_id": self.id,
                "voucher_number": voucher_number,
                "voucher_type": voucher_type,
                "voucher_date": self._parse_tally_date(child_text(node, "DATE")),
                "partner_name": child_text(node, "PARTYLEDGERNAME"),
                "narration": child_text(node, "NARRATION"),
                "amount": float(parse_decimal(child_text(node, "AMOUNT"))),
                "tally_master_id": child_text(node, "MASTERID"),
            }
            existing = JournalEntry.search(
                [("instance_id", "=", self.id), ("voucher_number", "=", voucher_number), ("voucher_type", "=", voucher_type)],
                limit=1,
            )
            journal_entry = existing
            if existing:
                existing.write(values)
            else:
                journal_entry = JournalEntry.create(values)
            if self.create_account_moves:
                move = self._upsert_account_move(journal_entry, node)
                journal_entry.move_id = move.id
            synced += 1
        self._set_status(_("Journal vouchers synchronized: %s") % synced)

    def _sync_orders(self):
        self.ensure_one()
        client = self._get_client()
        response = client.export_collection(
            collection_name="OdooOrderVoucherCollection",
            object_type="Voucher",
            fetch_fields=TALLY_VOUCHER_FIELDS,
        )
        records = client.parse_response(response)
        OrderSync = self.env["tally.order.sync"]
        synced = 0
        for node in records:
            voucher_type = child_text(node, "VOUCHERTYPENAME")
            if voucher_type not in ("Purchase Order", "Sales Order"):
                continue
            order_type = "purchase" if voucher_type == "Purchase Order" else "sale"
            source_number = (
                child_text(node, "VOUCHERNUMBER")
                or child_text(node, "BASICORDERREF")
                or child_text(node, "MASTERID")
            )
            if not source_number:
                continue
            values = {
                "instance_id": self.id,
                "order_type": order_type,
                "sync_direction": "inbound",
                "source_number": source_number,
                "order_date": self._parse_tally_date(child_text(node, "DATE")),
                "partner_name": child_text(node, "PARTYLEDGERNAME"),
                "amount_total": float(parse_decimal(child_text(node, "AMOUNT"))),
                "tally_master_id": child_text(node, "MASTERID"),
            }
            existing_sync = OrderSync.search(
                [("instance_id", "=", self.id), ("source_number", "=", source_number), ("order_type", "=", order_type), ("sync_direction", "=", "inbound")],
                limit=1,
            )
            if self.import_orders_to_odoo:
                odoo_doc = self._upsert_odoo_order(node, order_type, source_number)
                values["odoo_reference"] = odoo_doc.name
            if existing_sync:
                existing_sync.write(values)
            else:
                OrderSync.create(values)
            synced += 1
        self._set_status(_("Orders synchronized from Tally: %s") % synced)

    def _upsert_odoo_order(self, xml_node, order_type, source_number):
        self.ensure_one()
        partner_name = child_text(xml_node, "PARTYLEDGERNAME") or _("Unknown Tally Party")
        partner = self.env["res.partner"].search([("name", "=", partner_name)], limit=1)
        if not partner:
            if not self.auto_create_partners:
                raise UserError(_("Partner '%s' was not found and auto-create partners is disabled.") % partner_name)
            partner = self.env["res.partner"].create(
                {
                    "name": partner_name,
                    "supplier_rank": 1 if order_type == "purchase" else 0,
                    "customer_rank": 1 if order_type == "sale" else 0,
                    "company_id": False,
                }
            )
        if order_type == "sale":
            order = self.env["sale.order"].search([("client_order_ref", "=", source_number)], limit=1)
            values = {
                "partner_id": partner.id,
                "date_order": fields.Datetime.now(),
                "client_order_ref": source_number,
                "origin": "Tally",
                "company_id": self.company_id.id,
            }
            if order:
                order.order_line.unlink()
                order.write(values)
            else:
                order = self.env["sale.order"].create(values)
            for line_values in self._extract_inventory_lines(xml_node):
                order.write({"order_line": [(0, 0, line_values)]})
            return order
        order = self.env["purchase.order"].search([("partner_ref", "=", source_number)], limit=1)
        values = {
            "partner_id": partner.id,
            "date_order": fields.Datetime.now(),
            "partner_ref": source_number,
            "origin": "Tally",
            "company_id": self.company_id.id,
        }
        if order:
            order.order_line.unlink()
            order.write(values)
        else:
            order = self.env["purchase.order"].create(values)
        for line_values in self._extract_inventory_lines(xml_node, purchase=True):
            order.write({"order_line": [(0, 0, line_values)]})
        return order

    def _extract_inventory_lines(self, xml_node, purchase=False):
        self.ensure_one()
        lines = []
        for line_node in iter_children(xml_node, "ALLINVENTORYENTRIES.LIST"):
            item_name = child_text(line_node, "STOCKITEMNAME")
            if not item_name:
                continue
            product = self.env["product.product"].search([("name", "=", item_name)], limit=1)
            if not product:
                if not self.auto_create_products:
                    raise UserError(_("Product '%s' was not found and auto-create products is disabled.") % item_name)
                template = self.env["product.template"].create({"name": item_name})
                product = template.product_variant_id
            qty = parse_decimal(child_text(line_node, "BILLEDQTY", "ACTUALQTY", "QTY")) or 1
            amount = parse_decimal(child_text(line_node, "AMOUNT"))
            rate = parse_decimal(child_text(line_node, "RATE"))
            price_unit = rate or amount or 0
            if purchase:
                lines.append(
                    {
                        "product_id": product.id,
                        "name": item_name,
                        "product_qty": float(qty),
                        "price_unit": float(price_unit),
                        "date_planned": fields.Datetime.now(),
                    }
                )
            else:
                lines.append(
                    {
                        "product_id": product.id,
                        "name": item_name,
                        "product_uom_qty": float(qty),
                        "price_unit": float(price_unit),
                    }
                )
        return lines

    def _extract_ledger_entries(self, xml_node):
        entries = []
        for line_node in iter_children(xml_node, "ALLLEDGERENTRIES.LIST"):
            ledger_name = child_text(line_node, "LEDGERNAME")
            amount = parse_decimal(child_text(line_node, "AMOUNT"))
            is_deemed_positive = child_text(line_node, "ISDEEMEDPOSITIVE")
            if amount > 0 and is_deemed_positive.upper() == "YES":
                amount *= -1
            entries.append(
                {
                    "ledger_name": ledger_name,
                    "amount": amount,
                    "is_deemed_positive": is_deemed_positive,
                }
            )
        return entries

    def _resolve_account_for_ledger(self, ledger_name, amount):
        self.ensure_one()
        ledger_map = self.env["tally.ledger.map"].search(
            [("instance_id", "=", self.id), ("tally_name", "=", ledger_name)],
            limit=1,
        )
        if ledger_map and ledger_map.account_id:
            return ledger_map.account_id, ledger_map.partner_id
        partner = ledger_map.partner_id if ledger_map else self.env["res.partner"].search([("name", "=", ledger_name)], limit=1)
        if partner:
            account = partner.property_account_receivable_id if amount > 0 else partner.property_account_payable_id
            if account:
                return account, partner
        account = self.env["account.account"].search(
            [("company_id", "=", self.company_id.id), ("name", "=", ledger_name), ("deprecated", "=", False)],
            limit=1,
        )
        if account:
            return account, partner
        if self.suspense_account_id:
            return self.suspense_account_id, partner
        raise UserError(
            _("No account mapping found for Tally ledger '%s'. Configure a ledger map or suspense account.") % ledger_name
        )

    def _upsert_account_move(self, journal_entry, xml_node):
        self.ensure_one()
        if not self.accounting_journal_id:
            raise UserError(_("Please configure an accounting journal on the Tally instance before importing journal entries."))
        move_ref = "TALLY/%s/%s" % (
            journal_entry.voucher_type or "Voucher",
            journal_entry.voucher_number or journal_entry.tally_master_id or journal_entry.id,
        )
        move = self.env["account.move"].search(
            [
                ("company_id", "=", self.company_id.id),
                ("journal_id", "=", self.accounting_journal_id.id),
                ("ref", "=", move_ref),
            ],
            limit=1,
        )
        line_commands = []
        total_debit = 0.0
        total_credit = 0.0
        entries = self._extract_ledger_entries(xml_node)
        if not entries:
            fallback_amount = abs(journal_entry.amount)
            if not fallback_amount:
                fallback_amount = 0.0
            if not self.suspense_account_id:
                raise UserError(_("Voucher '%s' does not expose ledger lines and no suspense account is configured.") % move_ref)
            line_commands = [
                (
                    0,
                    0,
                    {
                        "name": journal_entry.partner_name or journal_entry.voucher_type or "Tally line",
                        "account_id": self.suspense_account_id.id,
                        "debit": fallback_amount,
                        "credit": 0.0,
                    },
                ),
                (
                    0,
                    0,
                    {
                        "name": journal_entry.narration or "Tally balancing line",
                        "account_id": self.suspense_account_id.id,
                        "debit": 0.0,
                        "credit": fallback_amount,
                    },
                ),
            ]
        else:
            for entry in entries:
                amount = float(abs(entry["amount"]))
                if not amount:
                    continue
                account, partner = self._resolve_account_for_ledger(entry["ledger_name"], entry["amount"])
                debit = amount if entry["amount"] < 0 else 0.0
                credit = amount if entry["amount"] > 0 else 0.0
                total_debit += debit
                total_credit += credit
                line_commands.append(
                    (
                        0,
                        0,
                        {
                            "name": entry["ledger_name"] or journal_entry.voucher_type or "Tally line",
                            "partner_id": partner.id if partner else False,
                            "account_id": account.id,
                            "debit": debit,
                            "credit": credit,
                        },
                    )
                )
            difference = round(total_debit - total_credit, 2)
            if difference and self.suspense_account_id:
                line_commands.append(
                    (
                        0,
                        0,
                        {
                            "name": "Tally balance adjustment",
                            "account_id": self.suspense_account_id.id,
                            "debit": 0.0 if difference > 0 else abs(difference),
                            "credit": abs(difference) if difference > 0 else 0.0,
                        },
                    )
                )
        move_vals = {
            "company_id": self.company_id.id,
            "journal_id": self.accounting_journal_id.id,
            "date": journal_entry.voucher_date or fields.Date.context_today(self),
            "ref": move_ref,
            "narration": journal_entry.narration,
            "line_ids": line_commands,
        }
        if move:
            if move.state == "posted":
                move.button_draft()
            move.line_ids.unlink()
            move.write(move_vals)
            return move
        return self.env["account.move"].create(move_vals)

    def _build_tally_ledger_xml(self, partner):
        parent_group = "Sundry Creditors" if partner.supplier_rank else "Sundry Debtors"
        address_lines = []
        if partner.street:
            address_lines.append("<ADDRESS>%s</ADDRESS>" % TallyXMLClient.xml_escape(partner.street))
        if partner.street2:
            address_lines.append("<ADDRESS>%s</ADDRESS>" % TallyXMLClient.xml_escape(partner.street2))
        return """
<LEDGER NAME="{name}" ACTION="Create">
    <NAME>{name}</NAME>
    <PARENT>{parent}</PARENT>
    <MAILINGNAME>{mailing}</MAILINGNAME>
    <GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE>
    <PARTYGSTIN>{gst}</PARTYGSTIN>
    <LEDGERPHONE>{phone}</LEDGERPHONE>
    <LEDGERMOBILE>{mobile}</LEDGERMOBILE>
    <EMAIL>{email}</EMAIL>
    <MAILINGNAME.LIST TYPE="String">
        <MAILINGNAME>{mailing}</MAILINGNAME>
    </MAILINGNAME.LIST>
    <ADDRESS.LIST TYPE="String">
        {address_lines}
    </ADDRESS.LIST>
</LEDGER>
        """.format(
            name=TallyXMLClient.xml_escape(partner.name),
            parent=TallyXMLClient.xml_escape(parent_group),
            mailing=TallyXMLClient.xml_escape(partner.display_name or partner.name),
            gst=TallyXMLClient.xml_escape(partner.vat or ""),
            phone=TallyXMLClient.xml_escape(partner.phone or ""),
            mobile=TallyXMLClient.xml_escape(partner.mobile or ""),
            email=TallyXMLClient.xml_escape(partner.email or ""),
            address_lines="".join(address_lines),
        )

    def _push_vendors(self):
        self.ensure_one()
        if not self.enable_outbound_sync:
            return
        client = self._get_client()
        domain = [("supplier_rank", ">", 0), ("company_id", "in", [False, self.company_id.id])]
        if self.last_vendor_push_at:
            domain.append(("write_date", ">", self.last_vendor_push_at))
        vendors = self.env["res.partner"].search(domain)
        pushed = 0
        for vendor in vendors:
            client.import_masters(self._build_tally_ledger_xml(vendor))
            self._ensure_ledger_map(vendor.name, "Sundry Creditors", partner=vendor)
            pushed += 1
        self.write({"last_vendor_push_at": fields.Datetime.now()})
        self._set_status(_("Vendors pushed to Tally: %s") % pushed)

    def _build_order_voucher_xml(self, order, order_type):
        voucher_type = "Sales Order" if order_type == "sale" else "Purchase Order"
        party_name = order.partner_id.name or "Unknown Party"
        date_value = fields.Date.to_string(order.date_order.date() if isinstance(order.date_order, datetime) else order.date_order)
        date_value = (date_value or "").replace("-", "")
        line_nodes = []
        order_lines = order.order_line
        for line in order_lines:
            qty = line.product_uom_qty if order_type == "sale" else line.product_qty
            line_nodes.append(
                """
<ALLINVENTORYENTRIES.LIST>
    <STOCKITEMNAME>{name}</STOCKITEMNAME>
    <RATE>{price}</RATE>
    <ACTUALQTY>{qty}</ACTUALQTY>
    <BILLEDQTY>{qty}</BILLEDQTY>
    <AMOUNT>{amount}</AMOUNT>
</ALLINVENTORYENTRIES.LIST>
                """.format(
                    name=TallyXMLClient.xml_escape(line.product_id.display_name or line.name),
                    price=line.price_unit,
                    qty=qty,
                    amount=(qty or 0.0) * line.price_unit,
                )
            )
        amount_total = order.amount_total
        return """
<VOUCHER VCHTYPE="{voucher_type}" ACTION="Create">
    <DATE>{date_value}</DATE>
    <VOUCHERTYPENAME>{voucher_type}</VOUCHERTYPENAME>
    <VOUCHERNUMBER>{number}</VOUCHERNUMBER>
    <PARTYLEDGERNAME>{party}</PARTYLEDGERNAME>
    <NARRATION>Synced from Odoo</NARRATION>
    <REFERENCE>{number}</REFERENCE>
    <BASICORDERREF>{number}</BASICORDERREF>
    <ALLLEDGERENTRIES.LIST>
        <LEDGERNAME>{party}</LEDGERNAME>
        <ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>
        <AMOUNT>{amount}</AMOUNT>
    </ALLLEDGERENTRIES.LIST>
    {lines}
</VOUCHER>
        """.format(
            voucher_type=TallyXMLClient.xml_escape(voucher_type),
            date_value=date_value,
            number=TallyXMLClient.xml_escape(order.name),
            party=TallyXMLClient.xml_escape(party_name),
            deemed="No" if order_type == "sale" else "Yes",
            amount=amount_total if order_type == "sale" else -amount_total,
            lines="".join(line_nodes),
        )

    def _push_sale_orders(self):
        self.ensure_one()
        if not self.enable_outbound_sync:
            return
        client = self._get_client()
        domain = [("company_id", "=", self.company_id.id), ("state", "in", ["draft", "sale"])]
        if self.last_sale_push_at:
            domain.append(("write_date", ">", self.last_sale_push_at))
        orders = self.env["sale.order"].search(domain)
        pushed = 0
        OrderSync = self.env["tally.order.sync"]
        for order in orders:
            client.import_vouchers(self._build_order_voucher_xml(order, "sale"))
            sync = OrderSync.search(
                [("instance_id", "=", self.id), ("source_number", "=", order.name), ("order_type", "=", "sale"), ("sync_direction", "=", "outbound")],
                limit=1,
            )
            values = {
                "instance_id": self.id,
                "order_type": "sale",
                "sync_direction": "outbound",
                "source_number": order.name,
                "order_date": order.date_order.date() if order.date_order else False,
                "partner_name": order.partner_id.name,
                "amount_total": order.amount_total,
                "odoo_reference": order.name,
            }
            if sync:
                sync.write(values)
            else:
                OrderSync.create(values)
            pushed += 1
        self.write({"last_sale_push_at": fields.Datetime.now()})
        self._set_status(_("Sale orders pushed to Tally: %s") % pushed)

    def _push_purchase_orders(self):
        self.ensure_one()
        if not self.enable_outbound_sync:
            return
        client = self._get_client()
        domain = [("company_id", "=", self.company_id.id), ("state", "in", ["draft", "purchase"])]
        if self.last_purchase_push_at:
            domain.append(("write_date", ">", self.last_purchase_push_at))
        orders = self.env["purchase.order"].search(domain)
        pushed = 0
        OrderSync = self.env["tally.order.sync"]
        for order in orders:
            client.import_vouchers(self._build_order_voucher_xml(order, "purchase"))
            sync = OrderSync.search(
                [("instance_id", "=", self.id), ("source_number", "=", order.name), ("order_type", "=", "purchase"), ("sync_direction", "=", "outbound")],
                limit=1,
            )
            values = {
                "instance_id": self.id,
                "order_type": "purchase",
                "sync_direction": "outbound",
                "source_number": order.name,
                "order_date": order.date_order.date() if order.date_order else False,
                "partner_name": order.partner_id.name,
                "amount_total": order.amount_total,
                "odoo_reference": order.name,
            }
            if sync:
                sync.write(values)
            else:
                OrderSync.create(values)
            pushed += 1
        self.write({"last_purchase_push_at": fields.Datetime.now()})
        self._set_status(_("Purchase orders pushed to Tally: %s") % pushed)

    def _join_address(self, xml_node):
        lines = []
        for address_node in iter_children(xml_node, "ADDRESS.LIST"):
            if address_node.text and address_node.text.strip():
                lines.append(address_node.text.strip())
            for child in address_node:
                text = (child.text or "").strip()
                if text:
                    lines.append(text)
        return "\n".join(lines)

    def _find_country(self, name):
        if not name:
            return self.env["res.country"]
        return self.env["res.country"].search([("name", "=ilike", name)], limit=1)

    def _company_snapshot_to_company_vals(self, snapshot):
        return {
            "name": snapshot.mailing_name or snapshot.name,
            "phone": snapshot.phone,
            "mobile": snapshot.mobile,
            "email": snapshot.email,
            "vat": snapshot.gst_number,
        }

    @api.model
    def _parse_tally_date(self, value):
        if not value:
            return False
        for fmt in ("%Y%m%d", "%d-%b-%y", "%d-%m-%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                continue
        return False

    @api.model
    def cron_run_tally_sync(self):
        instances = self.search([("active", "=", True), ("auto_sync_enabled", "=", True)])
        for instance in instances:
            try:
                if instance.last_sync_at:
                    next_allowed_at = instance.last_sync_at + timedelta(minutes=max(instance.sync_interval_minutes, 1))
                    if fields.Datetime.now() < next_allowed_at:
                        continue
                instance.action_sync_all()
            except Exception as exc:
                instance._set_status(_("Scheduled sync failed: %s") % exc, level="error")
        return True


class TallyCompanySnapshot(models.Model):
    _name = "tally.company.snapshot"
    _description = "Tally Company Snapshot"
    _order = "name"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    name = fields.Char(required=True, index=True)
    mailing_name = fields.Char()
    address = fields.Text()
    state_name = fields.Char()
    country_name = fields.Char()
    pincode = fields.Char()
    phone = fields.Char()
    mobile = fields.Char()
    email = fields.Char()
    gst_number = fields.Char()
    income_tax_number = fields.Char()


class TallyFieldMap(models.Model):
    _name = "tally.field.map"
    _description = "Tally Field Map"
    _order = "target_model, tally_field"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    target_model = fields.Selection(
        [
            ("company", "Company"),
            ("ledger", "Ledger / Partner"),
            ("voucher", "Voucher / Journal"),
            ("order", "Order"),
        ],
        required=True,
    )
    tally_field = fields.Char(required=True)
    odoo_field = fields.Char(required=True)
    direction = fields.Selection(
        [("inbound", "Inbound"), ("outbound", "Outbound"), ("both", "Both")],
        required=True,
        default="inbound",
    )
    notes = fields.Char()


class TallyLedgerMap(models.Model):
    _name = "tally.ledger.map"
    _description = "Tally Ledger Map"
    _order = "tally_name"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    tally_name = fields.Char(required=True, index=True)
    partner_role = fields.Selection(
        [("vendor", "Vendor"), ("customer", "Customer"), ("general", "General Ledger")],
        default="general",
        required=True,
    )
    partner_id = fields.Many2one("res.partner")
    account_id = fields.Many2one("account.account")
    journal_id = fields.Many2one("account.journal")
    last_seen_at = fields.Datetime()


class TallyLedgerSnapshot(models.Model):
    _name = "tally.ledger.snapshot"
    _description = "Tally Ledger Snapshot"
    _order = "name"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    ledger_map_id = fields.Many2one("tally.ledger.map")
    name = fields.Char(required=True, index=True)
    group_name = fields.Char()
    tally_master_id = fields.Char(index=True)
    gstin = fields.Char()
    phone = fields.Char()
    mobile = fields.Char()
    email = fields.Char()
    address = fields.Text()
    state_name = fields.Char()
    country_name = fields.Char()
    pincode = fields.Char()
    opening_balance = fields.Float()
    closing_balance = fields.Float()


class TallyTrialBalanceLine(models.Model):
    _name = "tally.trial.balance.line"
    _description = "Tally Trial Balance Line"
    _order = "name"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    name = fields.Char(required=True, index=True)
    group_name = fields.Char()
    debit = fields.Float()
    credit = fields.Float()
    balance = fields.Float()


class TallyBalanceSheetLine(models.Model):
    _name = "tally.balance.sheet.line"
    _description = "Tally Balance Sheet Line"
    _order = "section, name"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    name = fields.Char(required=True, index=True)
    group_name = fields.Char()
    section = fields.Selection([("asset", "Asset"), ("liability", "Liability")], required=True)
    amount = fields.Float()


class TallyJournalEntry(models.Model):
    _name = "tally.journal.entry"
    _description = "Tally Journal Entry"
    _order = "voucher_date desc, id desc"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    voucher_number = fields.Char(index=True)
    voucher_type = fields.Char()
    voucher_date = fields.Date()
    partner_name = fields.Char()
    narration = fields.Text()
    amount = fields.Float()
    tally_master_id = fields.Char(index=True)
    move_id = fields.Many2one("account.move", readonly=True)


class TallyOrderSync(models.Model):
    _name = "tally.order.sync"
    _description = "Tally Order Sync"
    _order = "order_date desc, id desc"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    order_type = fields.Selection([("sale", "Sale Order"), ("purchase", "Purchase Order")], required=True)
    sync_direction = fields.Selection([("inbound", "Inbound"), ("outbound", "Outbound")], default="inbound", required=True)
    source_number = fields.Char(required=True, index=True)
    order_date = fields.Date()
    partner_name = fields.Char()
    amount_total = fields.Float()
    tally_master_id = fields.Char(index=True)
    odoo_reference = fields.Char(help="Created or updated Odoo document reference.")


class TallySyncLog(models.Model):
    _name = "tally.sync.log"
    _description = "Tally Sync Log"
    _order = "create_date desc, id desc"

    instance_id = fields.Many2one("tally.integration.instance", required=True, ondelete="cascade")
    level = fields.Selection([("info", "Info"), ("warning", "Warning"), ("error", "Error")], default="info", required=True)
    message = fields.Text(required=True)
