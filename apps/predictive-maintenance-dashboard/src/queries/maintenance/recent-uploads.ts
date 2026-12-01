import type { ManagedQueryFactoryParams } from "@microsoft/fabric-interaction-manager";
import queryText from "./recent-uploads.dax?raw";
import { logTableQuery } from "./log-table-query";

const columnMetadata = {
    "[Uploaded at]": {
        name: "UploadedAt",
        displayName: "Uploaded at",
        format: "General Date",
    },
    "[Site]": {
        name: "Site",
        displayName: "Site",
    },
    "[Machine]": {
        name: "Machine",
        displayName: "Machine",
    },
    "[File name]": {
        name: "FileName",
        displayName: "File name",
    },
    "[Upload state]": {
        name: "UploadState",
        displayName: "Upload state",
    },
    "[Line count]": {
        name: "LineCount",
        displayName: "Line count",
        format: "0",
    },
};

export function recentUploads({ interactionFilters = [] }: ManagedQueryFactoryParams = {}) {
    return {
        connection: "maintenance",
        query: logTableQuery(queryText, interactionFilters),
        columnMetadata,
    };
}
