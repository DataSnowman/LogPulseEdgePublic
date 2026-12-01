import { insertInteractionFilters } from "@/lib/query-factory";

const interactionFilterMarkers = [
    "/*__SITE_VALUE_FILTERS__*/",
    "/*__MACHINE_VALUE_FILTERS__*/",
    "/*__SITE_CHECK_FILTERS__*/",
    "/*__MACHINE_CHECK_FILTERS__*/",
] as const;

export function logTableQuery(query: string, interactionFilters: readonly string[]): string {
    return interactionFilterMarkers.reduce(
        (filteredQuery, marker) => insertInteractionFilters(
            filteredQuery,
            interactionFilters,
            marker,
            "afterTable",
        ),
        query,
    );
}
