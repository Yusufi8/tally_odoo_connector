from decimal import Decimal, InvalidOperation
import re
from urllib.error import URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET


def local_name(tag):
    return tag.rsplit("}", 1)[-1].upper() if tag else ""


def first_child(node, *names):
    wanted = {name.upper() for name in names}
    for child in list(node):
        if local_name(child.tag) in wanted:
            return child
    return None


def child_text(node, *names, default=""):
    child = first_child(node, *names)
    if child is None:
        return default
    return (child.text or "").strip()


def iter_children(node, name):
    wanted = name.upper()
    for child in list(node):
        if local_name(child.tag) == wanted:
            yield child


def parse_decimal(value):
    if value in (None, ""):
        return Decimal("0")
    cleaned = re.sub(r"[^0-9.\-]", "", str(value))
    if not cleaned:
        return Decimal("0")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return Decimal("0")


class TallyXMLClient:
    def __init__(self, host, port, company_name=None, timeout=30):
        self.host = host or "127.0.0.1"
        self.port = int(port or 9000)
        self.company_name = company_name or ""
        self.timeout = timeout

    @property
    def endpoint(self):
        return f"http://{self.host}:{self.port}"

    @staticmethod
    def xml_escape(value):
        value = value or ""
        return (
            str(value)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;")
        )

    def request_xml(self, xml_payload):
        request = Request(
            self.endpoint,
            data=xml_payload.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return response.read().decode("utf-8", errors="ignore")
        except URLError as exc:
            reason = getattr(exc, "reason", exc)
            raise ConnectionError(f"Unable to connect to Tally at {self.endpoint}: {reason}") from exc

    def export_collection(self, collection_name, object_type, fetch_fields, filters=None, static_variables=None):
        filters = filters or []
        static_variables = static_variables or {}
        fetch_xml = "".join(f"<FETCH>{self.xml_escape(field)}</FETCH>" for field in fetch_fields)
        filters_xml = "".join(
            f"<SYSTEM TYPE=\"Formulae\" NAME=\"{self.xml_escape(name)}\">{expr}</SYSTEM>"
            for name, expr in filters
        )
        static_xml = "".join(
            f"<{self.xml_escape(name)}>{self.xml_escape(value)}</{self.xml_escape(name)}>"
            for name, value in static_variables.items()
        )
        company_xml = ""
        if self.company_name:
            company_xml = f"<SVCURRENTCOMPANY>{self.xml_escape(self.company_name)}</SVCURRENTCOMPANY>"
        filter_names = "".join(self.xml_escape(name) for name, _expr in filters)
        envelope = f"""<?xml version="1.0" encoding="utf-8"?>
<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>{self.xml_escape(collection_name)}</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        {company_xml}
        {static_xml}
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="{self.xml_escape(collection_name)}" ISMODIFY="No">
            <TYPE>{self.xml_escape(object_type)}</TYPE>
            {fetch_xml}
            <FILTERS>{filter_names}</FILTERS>
          </COLLECTION>
          {filters_xml}
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""
        return self.request_xml(envelope)

    def import_masters(self, object_xml):
        return self.request_xml(self._build_import_envelope("All Masters", object_xml))

    def import_vouchers(self, object_xml):
        return self.request_xml(self._build_import_envelope("Vouchers", object_xml))

    def _build_import_envelope(self, report_name, object_xml):
        company_xml = ""
        if self.company_name:
            company_xml = f"<SVCURRENTCOMPANY>{self.xml_escape(self.company_name)}</SVCURRENTCOMPANY>"
        return f"""<?xml version="1.0" encoding="utf-8"?>
<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>{self.xml_escape(report_name)}</REPORTNAME>
        <STATICVARIABLES>
          {company_xml}
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          {object_xml}
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""

    def parse_response(self, xml_text):
        root = ET.fromstring(xml_text)
        data_node = None
        for node in root.iter():
            if local_name(node.tag) == "DATA":
                data_node = node
                break
        if data_node is None:
            return []
        collection = None
        for child in list(data_node):
            if local_name(child.tag) == "COLLECTION":
                collection = child
                break
        if collection is None:
            return [child for child in list(data_node)]
        return list(collection)

    def parse_import_status(self, xml_text):
        root = ET.fromstring(xml_text)
        values = {"created": 0, "altered": 0, "errors": 0}
        for node in root.iter():
            name = local_name(node.tag)
            text = (node.text or "").strip()
            if name == "CREATED":
                values["created"] = int(text or 0)
            elif name == "ALTERED":
                values["altered"] = int(text or 0)
            elif name == "ERRORS":
                values["errors"] = int(text or 0)
        return values
