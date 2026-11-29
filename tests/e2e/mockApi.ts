import type { Page } from '@playwright/test';

/**
 * 前端 e2e 的确定性后端替身。
 * 目的：浏览器测试只验证 DOM/状态契约，不依赖真实行情与扫描耗时。
 */
export const DASHBOARD = {
  timestamp: '2026-11-28T16:00:00',
  market: {
    sentiment: -0.42,
    macro_gate: {
      state: 'BLOCK_NEW_RISK',
      multiplier: 0,
      reasoning: '宏观风险高，禁止新开仓位',
    },
    exposure: { state: 'neutral', exposure: 0.7 },
  },
  portfolio: { sharpe_ratio: 0.82, n_positions: 3 },
  total_candidates: 1,
};

const SCAN = {
  results: {
    多因子: [
      { 代码: '600519', 名称: '贵州茅台', 最新价: 1800.5, 涨跌幅: 1.23, 综合评分: 8.3 },
    ],
  },
};

const RISK = {
  macro_gate: DASHBOARD.market.macro_gate,
  alerts: [],
  stress_tests: {},
  var: {},
  correlation: {},
};

export async function mockApi(page: Page, overrides: Record<string, unknown> = {}) {
  const payloads: Record<string, unknown> = {
    '/api/dashboard': DASHBOARD,
    '/api/risk': RISK,
    '/api/scan': SCAN,
    '/api/audit': { reports: [], push_logs: [] },
    '/api/risk-exposure': {},
    '/api/risk/correlation': {},
    '/api/stock/600519': { factors: {} },
    '/api/score/600519': { score: {}, judge_panel: {} },
    '/api/sector-heatmap': [],
    '/api/trade-history': [],
    '/api/notifications': { notifications: [], total: 0 },
    '/api/notifications/stats': { by_type: {} },
    ...overrides,
  };

  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (Object.prototype.hasOwnProperty.call(payloads, path)) {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(payloads[path]) });
      return;
    }
    // 未知端点返回 null：多数渲染器以 `if (!data) return` 短路，避免用假结构制造假绿
    await route.fulfill({ status: 200, contentType: 'application/json', body: 'null' });
  });
}
