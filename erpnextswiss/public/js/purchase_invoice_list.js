(() => {
    const doctype = "Purchase Invoice";
    const nativeSettings = frappe.listview_settings[doctype] || {};
    const nativeIndicator = nativeSettings.get_indicator;
    const projectionFields = ["is_proposed", "current_payment_proposal", "payment_proposal_status"];

    function fallbackAccountingIndicator(doc) {
        if (doc.status === "Debit Note Issued") {
            return [__(doc.status), "gray", `status,=,${doc.status}`];
        }

        if (flt(doc.outstanding_amount) > 0 && cint(doc.docstatus) === 1 && cint(doc.on_hold)) {
            if (!doc.release_date) {
                return [__("On Hold"), "darkgrey"];
            }
            if (frappe.datetime.get_diff(doc.release_date, frappe.datetime.nowdate()) > 0) {
                return [__("Temporarily on Hold"), "darkgrey"];
            }
        }

        const statusColors = {
            "Unpaid": "orange",
            "Paid": "green",
            "Return": "gray",
            "Overdue": "red",
            "Partly Paid": "yellow",
            "Internal Transfer": "darkgrey"
        };

        if (statusColors[doc.status]) {
            return [__(doc.status), statusColors[doc.status], `status,=,${doc.status}`];
        }
    }

    frappe.listview_settings[doctype] = {
        ...nativeSettings,
        add_fields: [...new Set([...(nativeSettings.add_fields || []), ...projectionFields])],
        get_indicator(doc) {
            // The native ERPNext invoice status is the accounting truth. Payment
            // proposal and EBICS states stay in separate columns and filters.
            if (typeof nativeIndicator === "function") {
                return nativeIndicator.call(this, doc);
            }
            return fallbackAccountingIndicator(doc);
        }
    };
})();
