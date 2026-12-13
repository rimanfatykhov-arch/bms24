"use strict";

// Synthetic identifiers for the Academy webinar. One attributed deal represents one registration.
const academyScope = {
    company_uuid: "37e91aa2-5506-43dc-96d2-fa85eaef7c91",
    pipeline_id: "7",
    campaign: "academy-delegation",
    publication: "telegram-invite",
    period_start: "2026-11-30T00:00:00+03:00",
    as_of: "2026-12-06T23:59:59+03:00",
};
const academyDeals = Array.from({length: 9}, (_, index) => ({
    company_uuid: academyScope.company_uuid,
    ID: String(701 + index),
    DATE_CREATE: "2026-12-01T10:00:00+03:00",
    CATEGORY_ID: academyScope.pipeline_id,
    UTM_CAMPAIGN: academyScope.campaign,
    UTM_CONTENT: academyScope.publication,
    consultation_held: index < 4,
}));
const academyCrm = {scope: {...academyScope}, complete: true, deals: [...academyDeals, {...academyDeals[0]}]};
const academyPayments = [
    {entry_id: "R-01", deal_id: "701", amount_minor: 1200000},
    {entry_id: "R-02", deal_id: "703", amount_minor: 600000},
].map(row => ({...row, company_uuid: academyScope.company_uuid, currency: "RUB", status: "confirmed",
    kind: "payment", confirmed_at: "2026-12-04T14:00:00+03:00"}));
const academyFinance = {
    scope: {...academyScope}, currency: "RUB", complete: true,
    entries: [...academyPayments, {...academyPayments[0]}],
};

if (typeof module !== "undefined" && module.exports) {
    module.exports = {academyScope, academyCrm, academyFinance};
}
