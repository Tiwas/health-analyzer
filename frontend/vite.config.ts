import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { defineConfig, loadEnv, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

function readDefaultAppName(): string {
  try {
    const cfgPath = path.resolve(__dirname, 'src', 'config', 'app.ts');
    const src = fs.readFileSync(cfgPath, 'utf8');
    const m = src.match(/(?:DEFAULT_APP_NAME\s*=|appName:)\s*['"]([^'"]+)['"]/);
    if (m?.[1]) return m[1];
  } catch {
    // Fallback if config cannot be read
  }
  return 'App';
}

function isPortOpen(host: string, port: number, timeoutMs = 200): Promise<boolean> {
  return new Promise((resolve) => {
    const sock = net.connect({ host, port });
    let settled = false;
    const done = (ok: boolean) => {
      if (settled) return;
      settled = true;
      sock.destroy();
      resolve(ok);
    };
    sock.setTimeout(timeoutMs);
    sock.once('connect', () => done(true));
    sock.once('timeout', () => done(false));
    sock.once('error', () => done(false));
  });
}

function resolveFrontendPortFile(rootDir: string, env: Record<string, string>): string {
  const configured = (env.FRONTEND_PORT_FILE_PATH || process.env.FRONTEND_PORT_FILE_PATH || '').trim();
  if (configured) {
    return path.isAbsolute(configured) ? configured : path.resolve(rootDir, configured);
  }
  return path.resolve(rootDir, 'data', '.frontend_port');
}

function portLoggerPlugin(
  rootDir: string,
  env: Record<string, string>,
  appName: string,
  requestedPort: number,
  apiTarget: string,
): Plugin {
  const frontendPortFile = resolveFrontendPortFile(rootDir, env);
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

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function resolveBackendTarget(rootDir: string, env: Record<string, string>): Promise<string> {
  if (env.VITE_API_PROXY) return env.VITE_API_PROXY;
  if (process.env.VITE_API_PROXY) return process.env.VITE_API_PROXY;
  const fallbackPort = Number(env.BACKEND_PORT || process.env.BACKEND_PORT || 8000);
  const portFile = path.resolve(rootDir, 'data', '.backend_port');
  if (fs.existsSync(portFile)) {
    const portStr = fs.readFileSync(portFile, 'utf8').trim();
    if (/^\d+$/.test(portStr)) {
      const candidatePort = Number(portStr);
      if (candidatePort >= 1 && candidatePort <= 65535) {
        if (await isPortOpen('127.0.0.1', candidatePort)) {
          return `http://127.0.0.1:${candidatePort}`;
        }
        // If .backend_port was just written, the backend may still be initializing its DB before listening.
        // Wait briefly for the advertised port, and always prefer a fresh port file over the fallback port.
        let ageMs = Infinity;
        try {
          ageMs = Date.now() - fs.statSync(portFile).mtimeMs;
        } catch {
          ageMs = Infinity;
        }
        if (ageMs >= 0 && ageMs < 15_000) {
          for (let attempt = 0; attempt < 20; attempt++) {
            await delay(250);
            if (await isPortOpen('127.0.0.1', candidatePort)) {
              return `http://127.0.0.1:${candidatePort}`;
            }
          }
          return `http://127.0.0.1:${candidatePort}`;
        }
      }
    }
  }
  return `http://127.0.0.1:${fallbackPort}`;
}

export default defineConfig(async ({ mode }) => {
  const rootDir = path.resolve(__dirname, '..');
  const env = loadEnv(mode, rootDir, '');
  const appName = env.APP_NAME || process.env.APP_NAME || readDefaultAppName();
  const apiTarget = await resolveBackendTarget(rootDir, env);
  const port = Number(env.VITE_PORT || process.env.VITE_PORT || 5173);

  return {
    define: {
      __APP_NAME__: JSON.stringify(appName),
    },
    plugins: [react(), portLoggerPlugin(rootDir, env, appName, port, apiTarget)],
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
      headers: {
        'X-Frame-Options': 'DENY',
        'Content-Security-Policy': "frame-ancestors 'none'",
        'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer',
      },
      proxy: {
        '/api': {
          target: apiTarget,
          changeOrigin: false,
        },
      },
    },
  };
});
