import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  // While developing, the page comes from Vite and the API from the control plane.
  server: { proxy: { "/admin": "http://127.0.0.1:8001" } },
});
