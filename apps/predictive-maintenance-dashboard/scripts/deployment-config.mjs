import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'yaml';

export function deploymentConfig(config) {
  if (config.services?.staticHosting?.assetAccess !== 'protected'
    || config.services?.staticHosting?.enabled !== true
    || config.services?.auth?.enabled !== true
    || config.services?.auth?.fabric?.enabled !== true
    || ['data', 'storage', 'functions'].some((name) => config.services?.[name]?.enabled !== false)) {
    throw new Error('Analytics must use protected hosting, Fabric authentication and no owned data/storage/functions.');
  }
  if (!Array.isArray(config.connectors) || config.connectors.length !== 1) {
    throw new Error('Expected exactly one analytics connector.');
  }
  const connector = config.connectors[0];
  if (connector.name !== 'maintenance' || connector.type !== 'fabric-semanticmodel'
    || connector.auth?.type !== 'delegated'
    || connector.operations?.length !== 1 || connector.operations[0].name !== 'executeQuery') {
    throw new Error('Expected the delegated maintenance semantic-model query connector.');
  }
  return {
    id: config.id,
    connector: { workspace_id: connector.config.workspaceId, item_id: connector.config.itemId },
  };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  console.log(JSON.stringify(deploymentConfig(parse(readFileSync(resolve('rayfin/rayfin.yml'), 'utf8')))));
}
