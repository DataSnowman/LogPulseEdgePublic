import type { ConnectorConfig } from '@microsoft/rayfin-connectors';

// The Rayfin CLI populates this aggregate after real Lakehouse schema discovery.
export type AppConnectorsSchema = Record<string, never>;
export const connectorConfigs = {} as const satisfies Record<string, ConnectorConfig>;
