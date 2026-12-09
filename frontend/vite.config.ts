import { defineConfig, loadEnv, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

function portLoggerPlugin(requestedPort: number, apiTarget: string): Plugin {
  return {
    name: 'garmin-analyzer-port-logger',
    configureServer(server) {
      server.httpServer?.once('listening', () => {
        const addr = server.httpServer?.address();
        const actualPort = typeof addr === 'object' && addr ? addr.port : requestedPort;
        if (actualPort !== requestedPort) {
          console.log(
            `\n[GarminAnalyzer Frontend] Port ${requestedPort} var opptatt – byttet automatisk til port ${actualPort}`,
          );
        }
        console.log(
          `[GarminAnalyzer Frontend] Starter på: http://localhost:${actualPort} (API-proxy -> ${apiTarget})\n`,
        );
      });
    },
  };
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '');
  const apiTarget = env.VITE_API_PROXY || 'http://127.0.0.1:8000';
  const port = Number(env.VITE_PORT || 5173);

  return {
    plugins: [react(), portLoggerPlugin(port, apiTarget)],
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
