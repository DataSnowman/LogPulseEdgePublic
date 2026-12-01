import type { ManagedQueryFactoryParams } from "@microsoft/fabric-interaction-manager";
import { insertInteractionFilters } from "@/lib/query-factory";
import queryText from "./latest-overview.dax?raw";

const columnMetadata = {
    "[Latest scoring timestamp]": {
        name: "LatestScoringTimestamp",
        displayName: "Latest scoring timestamp",
    },
    "[Scored machines]": {
        name: "ScoredMachines",
        displayName: "Scored machines",
        format: "0",
    },
    "[Recommended machines]": {
        name: "RecommendedMachines",
        displayName: "Recommended machines",
        format: "0",
    },
    "[Average 14-day risk]": {
        name: "AverageRisk",
        displayName: "Average 14-day risk",
        format: "0.0%",
    },
};

export function latestOverview({ interactionFilters = [] }: ManagedQueryFactoryParams = {}) {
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
