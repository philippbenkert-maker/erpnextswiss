"""SVA Aargau annual wage declaration using the approved AKISLohn template."""

import re
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from xml.dom import minidom
from zipfile import ZipFile


TEMPLATE_SHA256 = "b8e096459b501f0cf8f17e056e2f35d9efead2e8cbfbd189d5d2d7baa16e215c"
MAX_TEMPLATE_BYTES = 1024 * 1024
MAX_ROWS = 65533 - 8  # Last row covered by the template's totals.
CANTONS = "AG AI AR BE BL BS FR GE GL GR JU LU NE NW OW SG SH SO SZ TG TI UR VD VS ZG ZH".split()
LANGUAGES = ("D", "F", "I", "E")
SHEET = "xl/worksheets/sheet1.xml"
STRINGS = "xl/sharedStrings.xml"
COLUMNS = "ABCDEFGHIJKLMNO"
STYLES = (38, 38, 25, 39, 40, 25, 25, 40, 26, 26, 27, 27, 26, 28, 8)


def ahv_number(value):
    value = (value or "").strip()
    if not re.fullmatch(r"756(?:[0-9]{10}|\.[0-9]{4}\.[0-9]{4}\.[0-9]{2})", value):
        raise ValueError
    digits = value.replace(".", "")
    check = sum(int(digit) * (1 if index % 2 == 0 else 3) for index, digit in enumerate(digits))
    if check % 10:
        raise ValueError
    return f"{digits[:3]}.{digits[3:7]}.{digits[7:11]}.{digits[11:]}"


def amount(value):
    # Strings preserve cents and distinguish an explicitly reconciled zero from an empty input.
    if not isinstance(value, str):
        raise ValueError
    value = value.strip()
    if not re.fullmatch(r"(?:[0-9]{1,10}|[0-9]{1,3}(?:['’][0-9]{3}){1,3})(?:[.,][0-9]{1,2})?", value):
        raise ValueError
    return Decimal(value.replace("'", "").replace("’", "").replace(",", "."))


def validate_template(content):
    return len(content) <= MAX_TEMPLATE_BYTES and sha256(content).hexdigest() == TEMPLATE_SHA256


def write_workbook(template, company, account, rows):
    if not validate_template(template):
        raise ValueError("Unrecognised AKISLohn original")
    if not 0 < len(rows) <= MAX_ROWS or any(len(row) != len(COLUMNS) or row[11] is not None for row in rows):
        raise ValueError("Invalid annual declaration rows")

    with ZipFile(BytesIO(template)) as source:
        # The fingerprint covers all workbook parts, including relationships. Keep the
        # portal's formatting, hidden columns, protection, notes and formulas intact.
        sheet = minidom.parseString(source.read(SHEET))
        strings = minidom.parseString(source.read(STRINGS))
        sheet_data = sheet.getElementsByTagName("sheetData")[0]
        existing_rows = {int(row.getAttribute("r")): row for row in sheet_data.getElementsByTagName("row")}
        header = {cell.getAttribute("r"): cell for row in (2, 3) for cell in existing_rows[row].getElementsByTagName("c")}
        indexed_strings = {
            "".join(t.firstChild.data for t in item.getElementsByTagName("t") if t.firstChild): index
            for index, item in enumerate(strings.getElementsByTagName("si"))
        }
        string_count = int(strings.documentElement.getAttribute("count"))
        string_length = len(strings.getElementsByTagName("si"))

        def set_value(cell, value):
            nonlocal string_count, string_length
            if isinstance(value, str):
                # SpreadsheetML treats this pattern as an escape even in ordinary text.
                value = re.sub(r"_(?=x[0-9a-fA-F]{4}_)", "_x005F_", value)
                if value not in indexed_strings:
                    item = strings.createElement("si")
                    text = strings.createElement("t")
                    text.appendChild(strings.createTextNode(value))
                    item.appendChild(text)
                    strings.documentElement.appendChild(item)
                    indexed_strings[value] = string_length
                    string_length += 1
                value = indexed_strings[value]
                string_count += 1
                cell.setAttribute("t", "s")
            elif isinstance(value, date):
                # Excel uses the 1900 date system in this template and counts 1900-02-29.
                value = (value - date(1899, 12, 31)).days + (value >= date(1900, 3, 1))
            xml_value = sheet.createElement("v")
            xml_value.appendChild(sheet.createTextNode(str(value)))
            cell.appendChild(xml_value)

        set_value(header["B2"], company)
        set_value(header["B3"], account)
        for index, values in enumerate(rows, 9):
            row = existing_rows.get(index)
            if row is None:
                row = sheet.createElement("row")
                row.setAttribute("r", str(index))
                sheet_data.appendChild(row)
            for cell in list(row.getElementsByTagName("c")):
                row.removeChild(cell)
            for column, style, value in zip(COLUMNS, STYLES, values, strict=True):
                if value is not None:
                    cell = sheet.createElement("c")
                    cell.setAttribute("r", f"{column}{index}")
                    cell.setAttribute("s", str(style))
                    set_value(cell, value)
                    row.appendChild(cell)

        for ref, total in (("F2", len(rows)), ("I2", sum(row[8] for row in rows))):
            node = header[ref].getElementsByTagName("v")[0]
            node.firstChild.data = str(total)
        last_row = max(len(rows) + 8, max(existing_rows))
        sheet.getElementsByTagName("dimension")[0].setAttribute("ref", f"A1:O{last_row}")
        strings.documentElement.setAttribute("count", str(string_count))
        strings.documentElement.setAttribute("uniqueCount", str(string_length))

        output = BytesIO()
        with ZipFile(output, "w") as target:
            replacements = {SHEET: sheet.toxml(encoding="UTF-8"), STRINGS: strings.toxml(encoding="UTF-8")}
            for item in source.infolist():
                content = replacements.get(item.filename)
                target.writestr(item, content if content is not None else source.read(item))
        return output.getvalue()
