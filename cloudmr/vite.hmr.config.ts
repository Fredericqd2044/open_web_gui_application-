// Vite dev server for CloudMR frontend work on 3002 (container cloudmr-webui-hmr).
//
// Same as the upstream vite.config.ts, plus one rule: the page is served only
// as http://hmr.localhost:3002. Browsers scope cookies by host, not port, so
// this keeps the 3002 session cookie apart from 3000 (host 127.0.0.1) and
// 3001 (host localhost). Its backend (WEBUI_BACKEND_URL) is the mock instance,
// whose CloudMR adapter has sign-in disabled and returns mock replies only.
import { defineConfig, mergeConfig, type Plugin } from 'vite';
import base from '../vite.config';

const CANONICAL_HOST = process.env.CLOUDMR_DEV_HOST || 'hmr.localhost:3002';

const canonicalHost = (): Plugin => ({
	name: 'cloudmr-canonical-host',
	configureServer(server) {
		// Added before Vite's own middleware, so it also covers the /api proxy.
		server.middlewares.use((req, res, next) => {
			if (req.headers.host === CANONICAL_HOST) return next();
			res.statusCode = 307;
			res.setHeader('Location', `http://${CANONICAL_HOST}${req.url ?? '/'}`);
			res.end();
		});
	}
});

// The CloudMR adapter's .dat upload API (uploads_app.py, port 8010), same origin
// as the page like on 3001. The Host stays hmr.localhost:3002, which the adapter
// checks; cookies are dropped (the upload API takes the Bearer token only).
const CLOUDMR_UPLOADS_URL = process.env.CLOUDMR_UPLOADS_URL || 'http://cloudmr-adapter-mock:8010';

export default mergeConfig(
	base,
	defineConfig({
		plugins: [canonicalHost()],
		server: {
			proxy: {
				'/cloudmr-api/uploads': {
					target: CLOUDMR_UPLOADS_URL,
					changeOrigin: false,
					configure: (proxy) => {
						proxy.on('proxyReq', (proxyReq) => proxyReq.removeHeader('cookie'));
					}
				}
			}
		}
	})
);
