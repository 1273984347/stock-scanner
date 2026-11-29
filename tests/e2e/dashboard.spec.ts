import { test, expect } from '@playwright/test';
import { mockApi } from './mockApi';

test.describe('Dashboard 当前 UI 契约', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page);
    await page.goto('/');
    await expect(page.locator('#heroStats .hero-stat')).toHaveCount(6);
  });

  test('页面标题与 hero 读数标签', async ({ page }) => {
    await expect(page).toHaveTitle(/Quant A-Share/);
    const stats = page.locator('#heroStats .hero-stat');
    await expect(stats.nth(0)).toContainText('市场情绪');
    await expect(stats.nth(1)).toContainText('宏观门控');
    await expect(stats.nth(2)).toContainText('建议仓位');
    await expect(stats.nth(3)).toContainText('组合夏普');
    await expect(stats.nth(4)).toContainText('候选股');
    await expect(stats.nth(5)).toContainText('持仓');
  });

  test('侧栏渲染 13 个导航项且可切换面板', async ({ page }) => {
    await expect(page.locator('#sidebar .sb-item')).toHaveCount(13);
    await page.locator('.sb-item[data-panel="risk"]').click();
    await expect(page.locator('#panel-risk')).toHaveClass(/active/);
    await expect(page.locator('.sb-item[data-panel="risk"]')).toHaveClass(/on/);
  });

  test('BLOCK_NEW_RISK 显示 0% 仓位乘数，不得显示 100%', async ({ page }) => {
    await expect(page.locator('#hero-macro')).toHaveText('拦截');
    await expect(page.locator('#exposureLabel')).toHaveText('仓位乘数: 0%');
    await expect(page.locator('#macroState')).toHaveText('拦截');
  });

  test('风控建议按真实状态给出禁止开仓，而非风控通过', async ({ page }) => {
    await expect(page.locator('#riskRecommendation')).toContainText('暂停新开仓');
    await expect(page.locator('#riskRecommendation')).not.toContainText('风控通过');
  });

  test('观察列表接真实扫描结果并标注走势示意', async ({ page }) => {
    await expect(page.locator('#watchGrid .tile').first()).toContainText('600519');
    await expect(page.locator('#watchGrid .spark-hint').first()).toHaveText('走势示意');
  });

  test('hero 日期来自数据时间戳而非当日', async ({ page }) => {
    await expect(page.locator('#heroSub')).toContainText('2026-11-28');
  });

  test('无关键控制台错误', async ({ page }) => {
    const errors: string[] = [];
    page.on('console', (msg) => {
      if (msg.type() === 'error') errors.push(msg.text());
    });
    await page.reload();
    await expect(page.locator('#heroStats .hero-stat')).toHaveCount(6);
    await page.waitForTimeout(1200);
    const critical = errors.filter(
      (e) => !/WebSocket|\[WS\]|net::ERR|Failed to fetch|401|422|Content Security Policy/.test(e),
    );
    expect(critical).toEqual([]);
  });
});
