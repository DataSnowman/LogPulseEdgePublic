import type { ManagedQueryFactoryParams } from "@microsoft/fabric-interaction-manager";
import queryText from "./log-record-counts.dax?raw";
import { logTableQuery } from "./log-table-query";

const columnMetadata = {
    "LogRecords[site_id]": {
        name: "Site",
        displayName: "Site",
    },
    "LogRecords[machine_id]": {
        name: "Machine",
        displayName: "Machine",
    },
    "[Log record count]": {
        name: "LogRecordCount",
        displayName: "Log records",
        format: "0",
    },
    "[IsGrandTotal]": {
        name: "IsGrandTotal",
    },
};

export function logRecordCounts({ interactionFilters = [] }: ManagedQueryFactoryParams = {}) {
    return {
        connection: "maintenance",
        query: logTableQuery(queryText, interactionFilters),
        columnMetadata,
    };
}
