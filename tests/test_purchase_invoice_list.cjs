const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const source = fs.readFileSync(
    path.join(__dirname, "..", "erpnextswiss", "public", "js", "purchase_invoice_list.js"),
    "utf8"
);

function loadSettings(nativeSettings = {}) {
    const frappe = {
        listview_settings: {"Purchase Invoice": nativeSettings},
        datetime: {
            nowdate: () => "2026-12-11",
            get_diff: (date, reference = "2026-12-11") => {
                const day = 24 * 60 * 60 * 1000;
                return Math.round((Date.parse(date) - Date.parse(reference)) / day);
            }
        }
    };
    const context = {
        frappe,
        __: value => value,
        flt: value => Number.parseFloat(value || 0),
        cint: value => Number.parseInt(value || 0, 10)
    };
    vm.runInNewContext(source, context);
    return frappe.listview_settings["Purchase Invoice"];
}

const settings = loadSettings();

test("payment proposal state never replaces the accounting invoice status", () => {
    const cases = [
        ["Paid", "Submitted - not sent", "green"],
        ["Overdue", "Awaiting bank outcome", "red"],
        ["Unpaid", "Draft proposal", "orange"],
        ["Partly Paid", "Sending to bank", "yellow"],
        ["Return", "Transmitted to bank", "gray"],
        ["Internal Transfer", "Transmission uncertain", "darkgrey"]
    ];

    for (const [invoiceStatus, proposalStatus, color] of cases) {
        const indicator = settings.get_indicator({
            status: invoiceStatus,
            payment_proposal_status: proposalStatus,
            docstatus: 1,
            outstanding_amount: invoiceStatus === "Paid" ? 0 : 100,
            on_hold: 0
        });
        assert.deepEqual(
            Array.from(indicator),
            [invoiceStatus, color, `status,=,${invoiceStatus}`]
        );
    }
});

test("native ERPNext status logic and list actions are preserved update-safely", () => {
    const nativeIndicator = function (doc) {
        return [`native:${doc.status}`, "purple", `status,=,${doc.status}`];
    };
    const onload = () => "native-onload";
    const merged = loadSettings({
        add_fields: ["supplier", "status"],
        get_indicator: nativeIndicator,
        onload
    });
    assert.deepEqual(
        Array.from(merged.get_indicator({status: "Future ERPNext Status", payment_proposal_status: "Draft proposal"})),
        ["native:Future ERPNext Status", "purple", "status,=,Future ERPNext Status"]
    );
    assert.equal(merged.onload, onload);
    assert.deepEqual(
        Array.from(merged.add_fields),
        ["supplier", "status", "is_proposed", "current_payment_proposal", "payment_proposal_status"]
    );
});

test("debit note and hold states retain ERPNext accounting priority", () => {
    assert.deepEqual(
        Array.from(settings.get_indicator({
            status: "Debit Note Issued",
            payment_proposal_status: "Awaiting bank outcome",
            docstatus: 1,
            outstanding_amount: -100
        })),
        ["Debit Note Issued", "gray", "status,=,Debit Note Issued"]
    );
    assert.deepEqual(
        Array.from(settings.get_indicator({
            status: "Unpaid",
            payment_proposal_status: "Submitted - not sent",
            docstatus: 1,
            outstanding_amount: 100,
            on_hold: 1,
            release_date: ""
        })),
        ["On Hold", "darkgrey"]
    );
    assert.deepEqual(
        Array.from(settings.get_indicator({
            status: "Unpaid",
            payment_proposal_status: "Submitted - not sent",
            docstatus: 1,
            outstanding_amount: 100,
            on_hold: 1,
            release_date: "2026-12-20"
        })),
        ["Temporarily on Hold", "darkgrey"]
    );
});

test("draft and cancelled documents remain available to the generic list renderer", () => {
    assert.equal(settings.get_indicator({status: "Draft", docstatus: 0}), undefined);
    assert.equal(settings.get_indicator({status: "Cancelled", docstatus: 2}), undefined);
});

test("fallback hold logic accepts numeric and serialized docstatus", () => {
    for (const docstatus of [1, "1"]) {
        assert.deepEqual(
            Array.from(settings.get_indicator({
                status: "Unpaid",
                docstatus,
                outstanding_amount: 100,
                on_hold: 1,
                release_date: ""
            })),
            ["On Hold", "darkgrey"]
        );
    }
});

test("technical payment fields remain available as separate columns and filters", () => {
    assert.ok(settings.add_fields.includes("is_proposed"));
    assert.ok(settings.add_fields.includes("current_payment_proposal"));
    assert.ok(settings.add_fields.includes("payment_proposal_status"));
});
