import fs from 'node:fs';
import path from 'node:path';
import { defineConfig, loadEnv, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

function readDefaultAppName(): string {
  try {
    const cfgPath = path.resolve(__dirname, 'src', 'config', 'app.ts');
    const src = fs.readFileSync(cfgPath, 'utf8');
    const m = src.match(/appName:\s*['"]([^'"]+)['"]/);
    if (m?.[1]) return m[1];
  } catch {
    // Fallback if config cannot be read
  }
  return 'App';
}

function portLoggerPlugin(rootDir: string, appName: string, requestedPort: number, apiTarget: string): Plugin {
  const frontendPortFile = path.resolve(rootDir, 'data', '.frontend_port');
  const removePortFile = () => {
    try {
      if (fs.existsSync(frontendPortFile)) {
        fs.unlinkSync(frontendPortFile);
      }
    } catch {
      // Ignore cleanup errors on shutdown
    }
  };

  return {
    name: 'health-analyzer-port-logger',
    transformIndexHtml(html) {
      return html.replace(/<title>.*?<\/title>/i, `<title>${appName}</title>`);
    },
    configureServer(server) {
      server.httpServer?.once('listening', () => {
        const addr = server.httpServer?.address();
        const actualPort = typeof addr === 'object' && addr ? addr.port : requestedPort;
        try {
          fs.mkdirSync(path.dirname(frontendPortFile), { recursive: true });
          fs.writeFileSync(frontendPortFile, String(actualPort), 'utf8');
        } catch {
          // Non-fatal if data dir is read-only
        }
        if (actualPort !== requestedPort) {
          console.log(
            `\n[${appName} Frontend] Port ${requestedPort} was busy – switched automatically to port ${actualPort}`,
          );
        }
        console.log(
          `[${appName} Frontend] Running on: http://localhost:${actualPort} (API proxy -> ${apiTarget})\n`,
        );
      });
      server.httpServer?.once('close', removePortFile);
      process.once('exit', removePortFile);
      process.once('SIGINT', () => {
        removePortFile();
        process.exit(0);
      });
      process.once('SIGTERM', () => {
        removePortFile();
        process.exit(0);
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
  const appName = env.APP_NAME || process.env.APP_NAME || readDefaultAppName();
  const apiTarget = resolveBackendTarget(rootDir, env);
  const port = Number(env.VITE_PORT || process.env.VITE_PORT || 5173);

  return {
    plugins: [react(), portLoggerPlugin(rootDir, appName, port, apiTarget)],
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
