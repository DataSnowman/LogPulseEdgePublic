import type { VisualizationSpec } from "@microsoft/fabric-visuals";
import type { ManagedQueryFactoryParams } from "@microsoft/fabric-interaction-manager";
import { insertInteractionFilters } from "@/lib/query-factory";
import queryText from "./site-risk.dax?raw";
import siteRiskSpec from "./site-risk.json";

const vegaLiteSpec: VisualizationSpec = siteRiskSpec as VisualizationSpec;

const columnMetadata = {
    "batch_predictions[site_id]": {
        name: "Site",
        displayName: "Site",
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

export function siteRisk({ interactionFilters = [] }: ManagedQueryFactoryParams = {}) {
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
