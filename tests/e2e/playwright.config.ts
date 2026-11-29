import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './',
  testMatch: '*.spec.ts',
  timeout: 60000,
  retries: 0,
  fullyParallel: false,
  workers: 1,
  use: {
    baseURL: 'http://127.0.0.1:8080',
    headless: true,
    viewport: { width: 1280, height: 720 },
    actionTimeout: 10000,
    ignoreHTTPSErrors: true,
  },
  // 只起静态文件服务；后端由 mockApi.ts 拦截，避免真实扫描与行情网络依赖
  webServer: {
    command: 'python -m http.server 8080 --bind 127.0.0.1 --directory static',
    cwd: '../..',
    url: 'http://127.0.0.1:8080/',
    reuseExistingServer: !process.env.CI,
    timeout: 30000,
  },
  reporter: [['list']],
});
