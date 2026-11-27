import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// The backend serves dist/ (HEALTH_STATIC_DIR) with an SPA fallback; hashed files under
// assets/ are cached for a year. `npm run dev` proxies /api to a local backend
// (health-assist web serve with HEALTH_DEV_IDENTITY on 127.0.0.1:8600).
export default defineConfig({
  plugins: [react()],
  build: { outDir: 'dist', emptyOutDir: true, chunkSizeWarningLimit: 1500 },
  server: { host: '127.0.0.1', port: 5173, strictPort: true, proxy: { '/api': 'http://127.0.0.1:8600' } },
});
