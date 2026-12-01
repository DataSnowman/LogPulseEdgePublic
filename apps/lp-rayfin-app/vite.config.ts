import react from '@vitejs/plugin-react';
import { rayfinLocalDev } from '@microsoft/rayfin-local-dev/vite';
import { defineConfig, loadEnv } from 'vite';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'VITE_');
  const port = env.VITE_PORT ? Number(env.VITE_PORT) : undefined;

  return {
    plugins: [react(), rayfinLocalDev()],
    ...(port ? { server: { port, strictPort: true } } : {}),
    build: { target: 'es2022' },
    esbuild: { target: 'es2022' },
    optimizeDeps: { esbuildOptions: { target: 'es2022' } },
  };
});
