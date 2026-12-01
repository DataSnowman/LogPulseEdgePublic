import { useState } from "react";
import {
    Activity,
    Moon,
    RotateCcw,
    Sun,
} from "lucide-react";
import { DataGrid } from "@microsoft/fabric-datagrid";
import { VegaVisual, KpiCard } from "@microsoft/fabric-visuals";
import type { DataTable } from "@microsoft/fabric-visuals-core";
import {
    InteractionManager,
} from "@microsoft/fabric-interaction-manager";
import type { InteractionConfiguration } from "@microsoft/fabric-interaction-manager";
import {
    InteractionManagerProvider,
    useInteractionManager,
    useManagedInteractionSource,
} from "@microsoft/fabric-interaction-manager/react";
import { useThemeContext } from "@/hooks/theme.context";
import { useQueryFactoryTarget } from "@/hooks/use-query-factory-target";
import {
    latestOverview,
    logRecordCounts,
    recentUploads,
    riskHistory,
    siteRisk,
    topMachines,
} from "@/queries/maintenance";
import { splitRollupDataTable } from "@/lib/to-data-table";
import { cn } from "@/lib/utils";

const interactionConfiguration: InteractionConfiguration = {
    semanticModelId: "00000000-0000-0000-0000-000000000000",
    fields: {
        Site: {
            table: "batch_predictions",
            column: "site_id",
            dataType: "string",
        },
        Machine: {
            table: "batch_predictions",
            column: "machine_id",
            dataType: "string",
        },
    },
    components: {
        overview: {
            kind: "custom",
            selectableFields: [],
            sourceEffect: "filter",
            canFilter: true,
            canHighlight: false,
            receivesInteractionsByDefault: true,
        },
        siteRisk: {
            kind: "visual",
            selectableFields: ["Site"],
            sourceEffect: "filter",
            canHighlight: false,
            canFilter: true,
            receivesInteractionsByDefault: true,
        },
        riskHistory: {
            kind: "visual",
            selectableFields: [],
            sourceEffect: "filter",
            canHighlight: false,
            canFilter: true,
            receivesInteractionsByDefault: true,
        },
        topMachines: {
            kind: "grid",
            selectableFields: ["Site", "Machine"],
            sourceEffect: "filter",
            canFilter: true,
            receivesInteractionsByDefault: true,
        },
        recentUploads: {
            kind: "grid",
            selectableFields: ["Site"],
            sourceEffect: "filter",
            canFilter: true,
            receivesInteractionsByDefault: true,
        },
        logRecordCounts: {
            kind: "grid",
            selectableFields: ["Site"],
            sourceEffect: "filter",
            canFilter: true,
            receivesInteractionsByDefault: true,
        },
    },
};

function getCell(table: DataTable | null, columnName: string): unknown {
    if (!table) return null;
    const columnIndex = table.columns.findIndex((column) => column.name === columnName);
    if (columnIndex < 0) return null;
    return table.rows[0]?.[columnIndex] ?? null;
}

function getMetric(table: DataTable, columnName: string) {
    const columnIndex = table.columns.findIndex((column) => column.name === columnName);
    const value = columnIndex < 0 ? null : table.rows[0]?.[columnIndex];
    return {
        value: typeof value === "number" ? value : null,
        format: columnIndex < 0 ? undefined : table.columns[columnIndex].format,
    };
}

function formatTimestamp(value: unknown): string | null {
    if (typeof value !== "string" && !(value instanceof Date)) return null;
    const date = value instanceof Date ? value : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
    }).format(date);
}

interface OverviewResult {
    status: "loading" | "refreshing" | "ready" | "error";
    data?: DataTable;
    error?: Error;
}

function LoadingPanel({ title, className = "" }: { title: string; className?: string }) {
    return (
        <section
            aria-label={`${title} loading`}
            aria-busy="true"
            className={cn("flex min-h-36 flex-col gap-4 rounded-xl border border-border bg-card p-5", className)}
        >
            <div className="h-5 w-48 animate-pulse rounded bg-muted" />
            <div className="flex-1 animate-pulse rounded-lg bg-muted" />
        </section>
    );
}

function FeedbackPanel({
    title,
    message,
    error = false,
    className = "",
}: {
    title: string;
    message: string;
    error?: boolean;
    className?: string;
}) {
    return (
        <section
            className={cn("flex min-h-36 flex-col justify-center gap-2 rounded-xl border border-border bg-card p-5", className)}
        >
            <h2 className="font-heading text-visual-title text-emphasis-foreground">{title}</h2>
            <p
                className={`text-300 leading-300 ${error ? "text-destructive" : "text-muted-foreground"}`}
                role={error ? "alert" : undefined}
            >
                {message}
            </p>
        </section>
    );
}

function OverviewSection({ result }: { result: OverviewResult }) {
    const { theme } = useThemeContext();

    if (result.status === "loading") {
        return (
            <div className="grid grid-cols-1 gap-(--grid-gap) sm:grid-cols-3">
                <LoadingPanel title="Scored machines" className="h-36" />
                <LoadingPanel title="Maintenance recommendations" className="h-36" />
                <LoadingPanel title="Average 14-day risk" className="h-36" />
            </div>
        );
    }

    if (result.status === "error") {
        return (
            <FeedbackPanel
                title="Latest scoring run"
                message={result.error?.message ?? "The scoring run could not be loaded."}
                error
                className="h-auto"
            />
        );
    }

    if (!result.data || result.data.rows.length === 0) {
        return (
            <FeedbackPanel
                title="Latest scoring run"
                message="No prediction data is available for the current selections."
                className="h-auto"
            />
        );
    }

    return (
        <div className="grid grid-cols-1 gap-(--grid-gap) sm:grid-cols-3">
            <KpiCard
                header={{ title: "Machines scored" }}
                theme={theme}
                callout={{ metric: getMetric(result.data, "ScoredMachines") }}
                containerRootClassName="h-36"
            />
            <KpiCard
                header={{ title: "Maintenance recommended" }}
                theme={theme}
                callout={{ metric: getMetric(result.data, "RecommendedMachines") }}
                containerRootClassName="h-36"
            />
            <KpiCard
                header={{ title: "Average 14-day risk" }}
                theme={theme}
                callout={{ metric: getMetric(result.data, "AverageRisk") }}
                containerRootClassName="h-36"
            />
            {result.status === "refreshing" && (
                <p className="text-200 text-muted-foreground sm:col-span-3" role="status">
                    Updating metrics…
                </p>
            )}
        </div>
    );
}

function SiteRiskPanel() {
    const { theme } = useThemeContext();
    const source = useManagedInteractionSource("siteRisk");
    const result = useQueryFactoryTarget("siteRisk", siteRisk, {});

    if (result.status === "loading") return <LoadingPanel title="Site risk and recommendations" className="xl:col-span-7" />;
    if (result.status === "error") {
        return <FeedbackPanel title="Site risk and recommendations" message={result.error.message} error className="xl:col-span-7" />;
    }
    if (result.data.rows.length === 0) {
        return <FeedbackPanel title="Site risk and recommendations" message="No site-level predictions match the current selections." className="xl:col-span-7" />;
    }

    return (
        <>
            <VegaVisual
                spec={siteRisk({}).vegaLiteSpec}
                data={result.data}
                theme={theme}
                header={{
                    title: "Site risk and recommendations",
                    subtitle: "Select a site to filter the other visuals",
                }}
                isCrossHighlightActive={result.isCrossHighlightActive}
                selections={source.selections}
                selectableFields={source.selectableFields}
                onInteraction={source.onInteraction}
                containerRootClassName="h-80 xl:col-span-7"
            />
            {source.error && (
                <p className="text-200 text-destructive xl:col-span-7" role="alert">
                    {source.error.message}
                </p>
            )}
            {result.status === "refreshing" && (
                <p className="text-200 text-muted-foreground xl:col-span-7" role="status">
                    Updating site risk…
                </p>
            )}
        </>
    );
}

function RiskHistoryPanel() {
    const { theme } = useThemeContext();
    const result = useQueryFactoryTarget("riskHistory", riskHistory, {});

    if (result.status === "loading") return <LoadingPanel title="Risk history" className="xl:col-span-5" />;
    if (result.status === "error") {
        return <FeedbackPanel title="Risk history" message={result.error.message} error className="xl:col-span-5" />;
    }
    if (result.data.rows.length === 0) {
        return <FeedbackPanel title="Risk history" message="No scoring history matches the current selections." className="xl:col-span-5" />;
    }

    return (
        <>
            <VegaVisual
                spec={riskHistory({}).vegaLiteSpec}
                data={result.data}
                theme={theme}
                header={{
                    title: "Risk history",
                    subtitle: "Average predicted maintenance probability by scoring run",
                }}
                isCrossHighlightActive={result.isCrossHighlightActive}
                containerRootClassName="h-80 xl:col-span-5"
            />
            {result.status === "refreshing" && (
                <p className="text-200 text-muted-foreground xl:col-span-5" role="status">
                    Updating risk history…
                </p>
            )}
        </>
    );
}

function TopMachinesPanel() {
    const { theme } = useThemeContext();
    const source = useManagedInteractionSource("topMachines");
    const result = useQueryFactoryTarget("topMachines", topMachines, {});

    if (result.status === "loading") return <LoadingPanel title="Highest-risk machines" className="h-96 xl:col-span-12" />;
    if (result.status === "error") {
        return <FeedbackPanel title="Highest-risk machines" message={result.error.message} error className="h-96 xl:col-span-12" />;
    }
    if (result.data.rows.length === 0) {
        return <FeedbackPanel title="Highest-risk machines" message="No machine predictions match the current selections." className="h-96 xl:col-span-12" />;
    }

    return (
        <>
            <DataGrid
                data={result.data}
                theme={theme}
                header={{
                    title: "Highest-risk machines",
                    subtitle: "Select a row to filter the site and history views",
                }}
                selections={source.selections}
                selectableFields={source.selectableFields}
                onInteraction={source.onInteraction}
                containerRootClassName="h-96 xl:col-span-12"
            />
            {source.error && (
                <p className="text-200 text-destructive xl:col-span-12" role="alert">
                    {source.error.message}
                </p>
            )}
            {result.status === "refreshing" && (
                <p className="text-200 text-muted-foreground xl:col-span-12" role="status">
                    Updating machine list…
                </p>
            )}
        </>
    );
}

function RecentUploadsPanel() {
    const { theme } = useThemeContext();
    const source = useManagedInteractionSource("recentUploads");
    const result = useQueryFactoryTarget("recentUploads", recentUploads, {});

    if (result.status === "loading") return <LoadingPanel title="Recent uploads" className="h-96 xl:col-span-7" />;
    if (result.status === "error") {
        return <FeedbackPanel title="Recent uploads" message={result.error.message} error className="h-96 xl:col-span-7" />;
    }
    if (result.data.rows.length === 0) {
        return <FeedbackPanel title="Recent uploads" message="No uploads match the current selections." className="h-96 xl:col-span-7" />;
    }

    return (
        <>
            <DataGrid
                data={result.data}
                theme={theme}
                header={{
                    title: "Recent uploads",
                    subtitle: "50 most recent uploads; select a site to filter the dashboard",
                }}
                selections={source.selections}
                selectableFields={source.selectableFields}
                onInteraction={source.onInteraction}
                containerRootClassName="h-96 xl:col-span-7"
            />
            {source.error && (
                <p className="text-200 text-destructive xl:col-span-7" role="alert">
                    {source.error.message}
                </p>
            )}
            {result.status === "refreshing" && (
                <p className="text-200 text-muted-foreground xl:col-span-7" role="status">
                    Updating recent uploads…
                </p>
            )}
        </>
    );
}

function LogRecordCountsPanel() {
    const { theme } = useThemeContext();
    const source = useManagedInteractionSource("logRecordCounts");
    const result = useQueryFactoryTarget("logRecordCounts", logRecordCounts, {});

    if (result.status === "loading") return <LoadingPanel title="Log records by machine" className="h-96 xl:col-span-5" />;
    if (result.status === "error") {
        return <FeedbackPanel title="Log records by machine" message={result.error.message} error className="h-96 xl:col-span-5" />;
    }

    const { bodyTable, grandTotalTable } = splitRollupDataTable(
        result.data,
        { rollupFlagColumns: ["IsGrandTotal"] },
    );
    if (bodyTable.rows.length === 0) {
        return <FeedbackPanel title="Log records by machine" message="No log records match the current selections." className="h-96 xl:col-span-5" />;
    }

    return (
        <>
            <DataGrid
                data={bodyTable}
                grandTotals={{ position: "bottom", data: grandTotalTable }}
                theme={theme}
                header={{
                    title: "Log records by machine",
                    subtitle: "Uploaded log rows grouped by site and machine",
                }}
                selections={source.selections}
                selectableFields={source.selectableFields}
                onInteraction={source.onInteraction}
                containerRootClassName="h-96 xl:col-span-5"
            />
            {source.error && (
                <p className="text-200 text-destructive xl:col-span-5" role="alert">
                    {source.error.message}
                </p>
            )}
            {result.status === "refreshing" && (
                <p className="text-200 text-muted-foreground xl:col-span-5" role="status">
                    Updating log record counts…
                </p>
            )}
        </>
    );
}

function DashboardContent() {
    const { isDark, toggleTheme } = useThemeContext();
    const interactionManager = useInteractionManager();
    const overview = useQueryFactoryTarget("overview", latestOverview, {});
    const overviewTable = overview.status === "ready" || overview.status === "refreshing"
        ? overview.data
        : null;
    const latestTimestamp = formatTimestamp(getCell(overviewTable, "LatestScoringTimestamp"));

    return (
        <div className="min-h-full bg-background px-4 py-6 text-foreground sm:px-6 lg:px-8">
            <div className="mx-auto flex w-full max-w-screen-2xl flex-col gap-6">
                <header className="flex flex-col gap-5 border-b border-border pb-5 sm:flex-row sm:items-end sm:justify-between">
                    <div className="flex items-start gap-4">
                        <div className="flex icon-size-600 shrink-0 items-center justify-center rounded-xl bg-brand text-on-brand">
                            <Activity aria-hidden="true" className="icon-size-300" />
                        </div>
                        <div>
                            <p className="text-200 font-semibold uppercase tracking-wider text-brand">
                                Predictive operations
                            </p>
                            <h1 className="font-page-title text-page-title text-emphasis-foreground">
                                Maintenance intelligence
                            </h1>
                            <p className="mt-1 font-page-subtitle text-page-subtitle text-muted-foreground">
                                Machine risk and preventive maintenance outlook
                            </p>
                        </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-3">
                        <div className="flex flex-col gap-1">
                            <span className="text-200 font-semibold uppercase tracking-wider text-muted-foreground">
                                Latest scoring run
                            </span>
                            <span className="text-200 font-medium text-foreground">
                                {latestTimestamp ?? "No scoring run available"}
                            </span>
                        </div>
                        <button
                            type="button"
                            onClick={() => interactionManager.clearAll()}
                            className="inline-flex min-h-10 items-center gap-2 rounded-lg border border-border bg-card px-3 text-200 font-medium text-foreground transition-colors hover:bg-accent focus:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                            aria-label="Clear all visual selections"
                        >
                            <RotateCcw aria-hidden="true" className="icon-size-200" />
                            Clear filters
                        </button>
                        <button
                            type="button"
                            onClick={toggleTheme}
                            className="inline-flex icon-size-500 items-center justify-center rounded-lg border border-border bg-card text-foreground transition-colors hover:bg-accent focus:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                            aria-label={`Switch to ${isDark ? "light" : "dark"} mode`}
                        >
                            {isDark
                                ? <Sun aria-hidden="true" className="icon-size-200" />
                                : <Moon aria-hidden="true" className="icon-size-200" />}
                        </button>
                    </div>
                </header>

                {overview.status === "refreshing" && (
                    <p className="text-200 text-muted-foreground" role="status">
                        Updating the latest scoring run…
                    </p>
                )}
                <OverviewSection result={overview} />

                <section aria-label="Prediction analysis" className="grid grid-cols-1 gap-(--grid-gap) xl:grid-cols-12">
                    <SiteRiskPanel />
                    <RiskHistoryPanel />
                    <TopMachinesPanel />
                </section>

                <section aria-label="Log ingestion" className="grid grid-cols-1 gap-(--grid-gap) xl:grid-cols-12">
                    <RecentUploadsPanel />
                    <LogRecordCountsPanel />
                </section>
            </div>
        </div>
    );
}

function App() {
    const [manager] = useState(() => new InteractionManager(interactionConfiguration));

    return (
        <InteractionManagerProvider manager={manager}>
            <DashboardContent />
        </InteractionManagerProvider>
    );
}

export default App;
