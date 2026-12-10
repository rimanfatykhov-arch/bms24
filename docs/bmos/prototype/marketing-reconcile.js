"use strict";

// Offline reconciliation of two extracts prepared for one authorised campaign scope.
function reconcileMarketing(scope, crm, finance) {
    const keys = ["company_uuid", "pipeline_id", "campaign", "publication", "period_start", "as_of"];
    if (!scope || !keys.every(key => typeof scope[key] === "string" && scope[key].trim() !== "")) {
        throw new Error("Не задана область сверки.");
    }
    function instant(value) {
        if (typeof value !== "string" || !/(Z|[+-]\d\d:\d\d)$/.test(value) || !Number.isFinite(Date.parse(value))) {
            throw new Error("Нужна дата с часовым поясом.");
        }
        return Date.parse(value);
    }
    const start = instant(scope.period_start);
    const cutoff = instant(scope.as_of);
    if (start > cutoff) throw new Error("Некорректный период сверки.");
    function checkScope(extract) {
        if (!extract || !keys.every(key => extract.scope?.[key] === scope[key])) {
            throw new Error("Компания, воронка, публикация или период выгрузки не совпадают.");
        }
    }
    function identifier(value) {
        if (typeof value !== "string" || !value.trim() || value !== value.trim()) {
            throw new Error("В строке отсутствует корректный идентификатор.");
        }
        return value;
    }
    // Return true for a new ID, false for an identical redelivery. A conflict blocks the report.
    function remember(records, key, value) {
        if (!records.has(key)) {
            records.set(key, value);
            return true;
        }
        if (records.get(key) !== value) {
            throw new Error("Один идентификатор связан с разными данными.");
        }
        return false;
    }

    checkScope(crm);
    if (!Array.isArray(crm.deals) || crm.complete !== true) {
        throw new Error("Для подсчёта заявок нужна полная выгрузка CRM по публикации.");
    }
    const deals = new Map();
    let consultations = 0;
    for (const deal of crm.deals) {
        const registered = instant(deal.DATE_CREATE);
        if (deal.company_uuid !== scope.company_uuid || deal.CATEGORY_ID !== scope.pipeline_id ||
                deal.UTM_CAMPAIGN !== scope.campaign || deal.UTM_CONTENT !== scope.publication ||
                registered < start || registered > cutoff || typeof deal.consultation_held !== "boolean") {
            throw new Error("Сделка вне области сверки или не указан факт консультации.");
        }
        const first = remember(deals, identifier(deal.ID), JSON.stringify([registered, deal.consultation_held]));
        if (first && deal.consultation_held) consultations++;
    }
    const result = {
        registrations: deals.size,
        consultations,
        confirmed_minor: null,
        finance_complete: false,
        confirmed_entries: 0,
        duplicates_crm: crm.deals.length - deals.size,
        duplicates_finance: 0,
    };
    if (finance === null) return result;
    checkScope(finance);
    if (!Array.isArray(finance.entries) || typeof finance.complete !== "boolean" || finance.currency !== "RUB") {
        throw new Error("Не указаны финансовые операции в RUB или полнота сверки.");
    }
    const entries = new Map();
    let total = 0n;
    for (const entry of finance.entries) {
        const confirmedAt = instant(entry.confirmed_at);
        if (entry.company_uuid !== scope.company_uuid || !deals.has(identifier(entry.deal_id))) {
            throw new Error("Операцию нельзя связать со сделкой этой компании и публикации.");
        }
        if (entry.currency !== "RUB" || entry.status !== "confirmed" ||
                !["payment", "refund"].includes(entry.kind) ||
                confirmedAt > cutoff || !Number.isSafeInteger(entry.amount_minor) || entry.amount_minor <= 0) {
            throw new Error("Некорректная подтверждённая операция или валюта.");
        }
        const signed = entry.kind === "refund" ? -entry.amount_minor : entry.amount_minor;
        if (remember(entries, identifier(entry.entry_id), JSON.stringify([entry.deal_id, signed, confirmedAt]))) {
            total += BigInt(signed);
        }
    }
    if (total > BigInt(Number.MAX_SAFE_INTEGER) || total < BigInt(Number.MIN_SAFE_INTEGER)) {
        throw new Error("Сумма превышает точность отчёта.");
    }
    result.finance_complete = finance.complete;
    result.confirmed_entries = entries.size;
    result.duplicates_finance = finance.entries.length - entries.size;
    if (finance.complete || entries.size > 0) result.confirmed_minor = Number(total);
    return result;
}

if (typeof module !== "undefined" && module.exports) {
    module.exports = {reconcileMarketing};
    if (require.main === module) {
        try {
            const files = process.argv.slice(2);
            if (files.length < 2 || files.length > 3) throw new Error("Укажите scope.json crm.json [finance.json].");
            const read = path => JSON.parse(require("node:fs").readFileSync(path, "utf8").replace(/^\uFEFF/, ""));
            const result = reconcileMarketing(read(files[0]), read(files[1]), files.length === 3 ? read(files[2]) : null);
            process.stdout.write(JSON.stringify(result, null, 2) + "\n");
        } catch (error) {
            process.stderr.write("Сверка остановлена. " + error.message + "\n");
            process.exitCode = 1;
        }
    }
}
