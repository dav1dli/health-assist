import { readdirSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

// pdf.js loads its image decoders (JBIG2 for black-and-white scans, JPEG 2000, colour
// profiles) at run time from `wasmUrl`; ship them as pdfjs/wasm/* (served from the app origin).
function pdfjsDecoders(): Plugin {
  const directory = fileURLToPath(new URL('./node_modules/pdfjs-dist/wasm/', import.meta.url));
  return {
    name: 'pdfjs-decoders',
    generateBundle() {
      for (const name of readdirSync(directory)) {
        if (/\.(wasm|js)$/.test(name)) this.emitFile({ type: 'asset', fileName: `pdfjs/wasm/${name}`, source: readFileSync(directory + name) });
      }
    },
  };
}

// The backend serves dist/ (HEALTH_STATIC_DIR) with an SPA fallback; hashed files under
// assets/ are cached for a year. `npm run dev` proxies /api to a local backend
// (health-assist web serve with HEALTH_DEV_IDENTITY on 127.0.0.1:8600).
export default defineConfig({
  plugins: [react(), pdfjsDecoders()],
  build: { outDir: 'dist', emptyOutDir: true, chunkSizeWarningLimit: 1500 },
  server: { host: '127.0.0.1', port: 5173, strictPort: true, proxy: { '/api': 'http://127.0.0.1:8600' } },
});
