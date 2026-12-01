import {
  ensureSignedInWithFabric,
  initEmbeddedAuth,
  signInWithBrokeredToken,
  type FabricAuthOptions,
} from '@microsoft/rayfin-auth-provider-fabric';
import { rayfinClient } from './rayfinClient';

function getFabricAuthOptions(): FabricAuthOptions | null {
  const workspaceId = import.meta.env.VITE_FABRIC_WORKSPACE_ID;
  const projectId = import.meta.env.VITE_FABRIC_ITEM_ID;
  const fabricPortalUrl = import.meta.env.VITE_FABRIC_PORTAL_URL;

  if (!workspaceId || !projectId || !fabricPortalUrl) {
    return null;
  }

  return {
    workspaceId,
    projectId,
    fabricPortalUrl,
    returnOrigin: window.location.origin,
  };
}

export async function initializeEmbeddedSignIn(): Promise<void> {
  const options = getFabricAuthOptions();
  if (options && rayfinClient) {
    if (import.meta.env.DEV) {
      const local = await import('@microsoft/rayfin-local-dev');
      if (local.isRayfinLocalAutoLoginEnabled()) {
        const token = await local.fetchRayfinLocalSessionToken();
        if (token) await signInWithBrokeredToken(rayfinClient.auth, token);
      }
    }
    await initEmbeddedAuth(rayfinClient.auth, options);
  }
}

export async function signIn(): Promise<void> {
  const options = getFabricAuthOptions();
  if (!options) {
    throw new Error('Fabric sign-in is unavailable until Rayfin environment values are configured.');
  }
  if (!rayfinClient) {
    throw new Error('Rayfin sign-in is unavailable until the API URL and publishable key are configured.');
  }

  await ensureSignedInWithFabric(rayfinClient.auth, options);
}
