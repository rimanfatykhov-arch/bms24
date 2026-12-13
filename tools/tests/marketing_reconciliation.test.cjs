"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {reconcileMarketing} = require("../../docs/bmos/prototype/marketing-reconcile.js");
const {academyScope, academyCrm, academyFinance} = require("../../docs/bmos/prototype/marketing-telegram-sample.js");
const reconcile = (crm, finance) => reconcileMarketing(academyScope, crm, finance);
const statement = changes => ({...academyFinance, ...changes});

test("repeated deals and receipts count once", () => {
    assert.deepEqual(reconcile(academyCrm, academyFinance), {
        registrations: 9, consultations: 4, confirmed_minor: 1800000, finance_complete: true,
        confirmed_entries: 2, duplicates_crm: 1, duplicates_finance: 1,
    });
});

test("complete zero, unknown and partial are distinct", () => {
    assert.equal(reconcile(academyCrm, null).confirmed_minor, null);
    assert.equal(reconcile(academyCrm, statement({complete:false, entries:[]})).confirmed_minor, null);
    assert.equal(reconcile(academyCrm, statement({complete:true, entries:[]})).confirmed_minor, 0);
    const partial = reconcile(academyCrm, statement({complete:false, entries:academyFinance.entries.slice(0,1)}));
    assert.equal(partial.confirmed_minor, 1200000);
    assert.equal(partial.finance_complete, false);
});

test("refunds reduce the result and retain exact cents", () => {
    const refund = {...academyFinance.entries[0], entry_id:"refund-1", kind:"refund", amount_minor:125};
    const result = reconcile(academyCrm, statement({entries:[...academyFinance.entries, refund, refund]}));
    assert.equal(result.confirmed_minor, 1799875);
    assert.equal(result.confirmed_entries, 3);
});

test("conflicting duplicate and incomplete CRM stop the report", () => {
    const conflict = {...academyCrm.deals[0], consultation_held:false};
    assert.throws(() => reconcile({...academyCrm, deals:[...academyCrm.deals, conflict]}, null));
    assert.throws(() => reconcile({...academyCrm, complete:false}, null));
    const payment = {...academyFinance.entries[0], amount_minor:50};
    assert.throws(() => reconcile(academyCrm, statement({entries:[...academyFinance.entries, payment]})));
});

test("scope checked at extract and individual row boundaries", () => {
    for (const field of Object.keys(academyScope)) {
        const scope = {...academyScope, [field]:"other"};
        assert.throws(() => reconcile({...academyCrm, scope}, null));
        assert.throws(() => reconcile(academyCrm, statement({scope})));
    }
    for (const change of [{company_uuid:"another-company"}, {CATEGORY_ID:"9"}, {UTM_CONTENT:"email"},
            {UTM_CAMPAIGN:"other"}, {DATE_CREATE:"2026-11-29T23:59:59+03:00"}]) {
        assert.throws(() => reconcile({...academyCrm, deals:[{...academyCrm.deals[0], ...change}]}, null));
    }
});

test("unmatched, late, pending and mixed-currency payments are rejected", () => {
    for (const change of [{company_uuid:"another-company"}, {deal_id:"799"}, {currency:"EUR"},
            {status:"pending"}, {amount_minor:1.75}, {confirmed_at:"2026-12-07T00:00:00+03:00"}]) {
        const entry = {...academyFinance.entries[0], ...change};
        assert.throws(() => reconcile(academyCrm, statement({entries:[entry]})));
    }
});
