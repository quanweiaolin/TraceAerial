import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// 开发环境下代理/aliyun/*到本地跑的aerial_backend——8088是这个项目里
// aerial_backend固定用的端口(其余后端服务也占用这台机器上别的端口，不要
// 改这个)，不用每次改VITE_API_BASE_URL；生产构建不受影响(fetch走
// VITE_API_BASE_URL，没配就是同源，由部署时的反向代理负责转发)。
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/aliyun": {
        target: process.env.VITE_DEV_PROXY_TARGET ?? "http://localhost:8088",
        changeOrigin: true,
      },
    },
  },
});
