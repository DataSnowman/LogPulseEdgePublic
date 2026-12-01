import type { VisualizationSpec } from "@microsoft/fabric-visuals";
import type { ManagedQueryFactoryParams } from "@microsoft/fabric-interaction-manager";
import { insertInteractionFilters } from "@/lib/query-factory";
import queryText from "./risk-history.dax?raw";
import riskHistorySpec from "./risk-history.json";

const vegaLiteSpec: VisualizationSpec = riskHistorySpec as VisualizationSpec;

const columnMetadata = {
    "batch_predictions[scoring_timestamp]": {
        name: "ScoringTimestamp",
        displayName: "Scoring timestamp",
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

export function riskHistory({ interactionFilters = [] }: ManagedQueryFactoryParams = {}) {
    return {
        connection: "maintenance",
        query: insertInteractionFilters(
            queryText,
            interactionFilters,
            "/*__FILTER_ARGUMENTS__*/",
            "beforeMeasures",
        ),
        columnMetadata,
        vegaLiteSpec,
    };
}
