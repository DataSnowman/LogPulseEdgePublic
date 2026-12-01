import type { ManagedQueryFactoryParams } from "@microsoft/fabric-interaction-manager";
import { insertInteractionFilters } from "@/lib/query-factory";
import queryText from "./top-machines.dax?raw";

const columnMetadata = {
    "batch_predictions[site_id]": {
        name: "Site",
        displayName: "Site",
    },
    "batch_predictions[machine_id]": {
        name: "Machine",
        displayName: "Machine",
    },
    "[14-day maintenance probability]": {
        name: "MaintenanceProbability",
        displayName: "14-day maintenance probability",
        format: "0.0%",
    },
    "[Maintenance recommended]": {
        name: "MaintenanceRecommended",
        displayName: "Maintenance recommended",
        format: "0",
    },
};

export function topMachines({ interactionFilters = [] }: ManagedQueryFactoryParams = {}) {
    return {
        connection: "maintenance",
        query: insertInteractionFilters(
            queryText,
            interactionFilters,
            "/*__FILTER_ARGUMENTS__*/",
            "beforeMeasures",
        ),
        columnMetadata,
    };
}
