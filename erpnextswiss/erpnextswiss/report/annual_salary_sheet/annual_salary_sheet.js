// Copyright (c) 2021, libracore (https://www.libracore.com) and contributors
// For license information, please see license.txt
/* eslint-disable */

frappe.query_reports["Annual Salary Sheet"] = {
    "filters": [
        {
            'fieldname': 'company',
            'label': __("Company"),
            'fieldtype': 'Link',
            'options': 'Company',
            'default': frappe.defaults.get_global_default('company'),
            'reqd': 1
        },
        {
            'fieldname': 'fiscal_year',
            'label': __("Fiscal Year"),
            'fieldtype': 'Link',
            'options': 'Fiscal Year',
            'default': frappe.defaults.get_global_default('fiscal_year'),
            'reqd': 1
        },
        {
            'fieldname': 'employee',
            'label': __("Employee"),
            'fieldtype': 'Link',
            'options': 'Employee',
            'reqd': 0
        },
        {
            'fieldname': 'suppress_empty_lines',
            'label': __("Suppress empty lines"),
            'fieldtype': 'Check',
            'default': 1
        }
    ],
    onload(report) {
        if (frappe.user.has_role("HR Manager") || frappe.session.user === "Administrator") {
            report.page.add_inner_button(__("SVA Aargau XLSX"), () => open_sva_aargau_export(report));
        }
    }
};

async function open_sva_aargau_export(report) {
    const company = report.get_filter_value("company");
    if (!company) {
        frappe.msgprint(__("Select a company for the annual declaration."));
        return;
    }

    const api = "erpnextswiss.erpnextswiss.report.annual_salary_sheet.sva_aargau";
    const cantons = "AG AI AR BE BL BS FR GE GL GR JU LU NE NW OW SG SH SO SZ TG TI UR VD VS ZG ZH".split(" ");
    const languages = ["D", "F", "I", "E"];
    const fiscal_year = report.get_filter_value("fiscal_year");
    const fiscal = fiscal_year
        ? await frappe.db.get_value("Fiscal Year", fiscal_year, "year_end_date").catch(() => null)
        : null;
    const current_year = Number(frappe.datetime.get_today().slice(0, 4));
    const fiscal_end_year = Number(fiscal?.message?.year_end_date?.slice(0, 4));
    const default_year = fiscal_end_year >= 2023 && fiscal_end_year <= current_year ? fiscal_end_year : current_year;

    const setup = new frappe.ui.Dialog({
        title: __("SVA Aargau annual wage declaration"),
        fields: [
            {fieldname: "company", label: __("Company"), fieldtype: "Data", default: company, read_only: 1},
            {fieldname: "year", label: __("Realisation year (payment or credit)"), fieldtype: "Int", default: default_year, reqd: 1},
            {fieldname: "account", label: __("SVA Aargau account number (AbrNr)"), fieldtype: "Data", reqd: 1},
            {fieldname: "canton", label: __("Default work canton"), fieldtype: "Select", options: ["", ...cantons]},
            {fieldname: "language", label: __("Default language"), fieldtype: "Select", options: ["", ...languages]}
        ],
        primary_action_label: __("Prepare declaration"),
        async primary_action(values) {
            setup.get_primary_btn().prop("disabled", true);
            try {
                const {message} = await frappe.call({
                    method: api + ".prepare",
                    args: {company, year: values.year},
                    type: "GET"
                });
                setup.$wrapper.one("hidden.bs.modal", () => open_sva_aargau_rows(api, values, message, cantons, languages));
                setup.hide();
            } finally {
                setup.get_primary_btn().prop("disabled", false);
            }
        }
    });
    setup.show();
}

function open_sva_aargau_rows(api, settings, candidates, cantons, languages) {
    const columns = [
        {fieldname: "employee", label: __("Employee"), fieldtype: "Link", options: "Employee", in_list_view: 1, columns: 2,
            get_query: () => ({filters: {company: settings.company}})},
        {fieldname: "period_from", label: __("From"), fieldtype: "Date", in_list_view: 1, columns: 2},
        {fieldname: "period_to", label: __("To"), fieldtype: "Date", in_list_view: 1, columns: 2},
        {fieldname: "ahv_wage", label: __("AHV wage"), fieldtype: "Data", in_list_view: 1, columns: 1},
        {fieldname: "alv_wage", label: __("ALV wage"), fieldtype: "Data", in_list_view: 1, columns: 1},
        {fieldname: "fak_paid", label: __("FAK paid"), fieldtype: "Data", in_list_view: 1, columns: 1},
        {fieldname: "out_of_scope", label: __("Out of scope"), fieldtype: "Check", in_list_view: 1, columns: 1},
        {fieldname: "canton", label: __("Work canton"), fieldtype: "Select", options: ["", ...cantons], default: settings.canton},
        {fieldname: "language", label: __("Language (D, F, I, E)"), fieldtype: "Select", options: ["", ...languages], default: settings.language},
        {fieldname: "left_employment", label: __("End date is the date of departure"), fieldtype: "Check"},
        {fieldname: "waives_allowance", label: __("Documented waiver of the pensioner allowance"), fieldtype: "Check"}
    ];
    const dialog = new frappe.ui.Dialog({
        title: __("SVA Aargau annual wage declaration {0}", [settings.year]),
        size: "extra-large",
        fields: [
            {fieldname: "instructions", fieldtype: "HTML"},
            {fieldname: "rows", label: __("Declaration rows"), fieldtype: "Table", fields: columns,
                data: candidates.map(row => ({...row, canton: settings.canton, language: settings.language}))},
            {fieldname: "original", fieldtype: "HTML"},
            {fieldname: "confirmed", label: __("I reconciled the full annual declaration and confirm that none of these rows has a FAK contribution exemption."), fieldtype: "Check", reqd: 1}
        ],
        primary_action_label: __("Download XLSX"),
        async primary_action(values) {
            const template = file[0].files[0];
            if (!template) {
                frappe.msgprint(__("Select the unmodified SVA Aargau AKISLohn original (Lohnmeldedatei.xlsx)."));
                return;
            }
            dialog.get_primary_btn().prop("disabled", true);
            try {
                await download_sva_aargau(api, settings, values, template);
            } finally {
                dialog.get_primary_btn().prop("disabled", false);
            }
        }
    });
    $("<p>").text(__("Suggested rows come from submitted salary slips by posting date. Reconcile the employees, periods, actual work canton and payment year with payroll. Add other payment periods if applicable and mark employees who need no declaration as out of scope.")).appendTo(dialog.fields_dict.instructions.$wrapper);
    $("<p>").text(__("Enter the verified AHV and ALV assessment bases and the family allowances paid in CHF. Use 0 explicitly where applicable. Open a row to edit its work canton, language, departure or waiver.")).appendTo(dialog.fields_dict.instructions.$wrapper);
    const label = $("<label>").text(__("Original AKISLohn workbook from SVA Aargau")).appendTo(dialog.fields_dict.original.$wrapper);
    const file = $("<input>", {type: "file", accept: ".xlsx", class: "form-control"}).appendTo(label);
    dialog.show();
}

async function download_sva_aargau(api, settings, values, template) {
    const form = new FormData();
    for (const field of ["company", "year", "account"]) {
        form.append(field, settings[field]);
    }
    form.append("rows", JSON.stringify(values.rows || []));
    form.append("confirmed", values.confirmed ? "1" : "0");
    form.append("template", template);
    try {
        const response = await fetch("/api/method/" + api + ".download", {
            method: "POST",
            headers: {"X-Frappe-CSRF-Token": frappe.csrf_token},
            body: form
        });
        if (!response.ok || !response.headers.get("Content-Type")?.includes("spreadsheetml.sheet")) {
            const error = await response.json().catch(() => ({}));
            const message = JSON.parse(error._server_messages || "[]").map(item => JSON.parse(item).message).find(Boolean);
            throw new Error(message || __("The SVA workbook could not be downloaded."));
        }
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement("a");
        link.href = url;
        link.download = `SVA-Aargau-Lohnmeldung-${settings.year}.xlsx`;
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
        frappe.msgprint(frappe.utils.escape_html(error.message));
    }
}
