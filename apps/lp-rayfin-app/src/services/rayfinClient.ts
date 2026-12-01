import { ConnectorsRayfinClient } from '@microsoft/rayfin-client';
import type { AppSchema } from '../../rayfin/data/schema';
import { connectorConfigs, type AppConnectorsSchema } from '../lib/connectors';

const baseUrl = import.meta.env.VITE_RAYFIN_API_URL;
const publishableKey = import.meta.env.VITE_RAYFIN_PUBLISHABLE_KEY;

export const rayfinClient = baseUrl && publishableKey
  ? new ConnectorsRayfinClient<AppSchema, Record<string, never>, AppConnectorsSchema>({
    baseUrl, publishableKey, authStorage: true, connectors: connectorConfigs,
  })
  : null;
