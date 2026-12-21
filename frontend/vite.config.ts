import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 开发期同源：浏览器只和 Vite（5173）说话，/api/* 由 Vite 转发给 FastAPI（8000）。
// 浏览器眼里没有跨源请求，所以后端不需要 CORS；生产环境由 nginx 做同样的反代。
export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        rewrite: (path) => path.replace(/^\/api/, ''),
        // 上游（FastAPI）中途断开时，Vite 的代理默认不会关掉到浏览器那一段：
        // SSE 连接会"假活"，EventSource 收不到错误也就不会重连（S3-D4 实测：直连 3 秒断，经代理一直挂着）。
        // 这里在上游响应没完整收完就关闭时，把下游 socket 也销毁，浏览器才会进入重连并带上 Last-Event-ID。
        configure: (proxy) => {
          proxy.on('proxyRes', (proxyRes, _req, res) => {
            proxyRes.on('close', () => {
              if (!proxyRes.complete) res.destroy()
            })
          })
        },
      },
    },
  },
})
