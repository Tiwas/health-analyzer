import fs from 'node:fs';
import path from 'node:path';
import { defineConfig, loadEnv, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

function portLoggerPlugin(appName: string, requestedPort: number, apiTarget: string): Plugin {
  return {
    name: 'health-analyzer-port-logger',
    configureServer(server) {
      server.httpServer?.once('listening', () => {
        const addr = server.httpServer?.address();
        const actualPort = typeof addr === 'object' && addr ? addr.port : requestedPort;
        if (actualPort !== requestedPort) {
          console.log(
            `\n[${appName} Frontend] Port ${requestedPort} var opptatt – byttet automatisk til port ${actualPort}`,
          );
        }
        console.log(
          `[${appName} Frontend] Starter på: http://localhost:${actualPort} (API-proxy -> ${apiTarget})\n`,
        );
      });
    },
  };
}

function resolveBackendTarget(rootDir: string, env: Record<string, string>): string {
  if (env.VITE_API_PROXY) return env.VITE_API_PROXY;
  if (process.env.VITE_API_PROXY) return process.env.VITE_API_PROXY;
  const portFile = path.resolve(rootDir, 'data', '.backend_port');
  if (fs.existsSync(portFile)) {
    const portStr = fs.readFileSync(portFile, 'utf8').trim();
    if (/^\d+$/.test(portStr)) {
      return `http://127.0.0.1:${portStr}`;
    }
  }
  return 'http://127.0.0.1:8000';
}

export default defineConfig(({ mode }) => {
  const rootDir = path.resolve(__dirname, '..');
  const env = loadEnv(mode, rootDir, '');
  const appName = env.APP_NAME || process.env.APP_NAME || 'Health Analyzer';
  const apiTarget = resolveBackendTarget(rootDir, env);
  const port = Number(env.VITE_PORT || process.env.VITE_PORT || 5173);

  return {
    plugins: [react(), portLoggerPlugin(appName, port, apiTarget)],
    build: {
      rollupOptions: {
        output: {
          manualChunks: {
            'vendor-maplibre': ['maplibre-gl'],
            'vendor-recharts': ['recharts'],
          },
        },
      },
    },
    server: {
      port,
      strictPort: false,
      proxy: {
        '/api': {
          target: apiTarget,
          changeOrigin: true,
        },
      },
    },
  };
});
