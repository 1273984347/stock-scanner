import { test, expect } from '@playwright/test';
import { mockApi } from './mockApi';

test.describe('功能面板（当前 DOM 契约）', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page);
    await page.goto('/');
    await expect(page.locator('#heroStats .hero-stat')).toHaveCount(6);
  });

  test('侧栏分组与导航项', async ({ page }) => {
    await expect(page.locator('#sidebar .sb-head')).toHaveCount(4);
    await expect(page.locator('#sidebar .sb-item')).toHaveCount(13);
    await expect(page.locator('.sb-item[data-panel="strategy"]')).toBeVisible();
  });

  test('策略对比面板可切换且输入存在', async ({ page }) => {
    await page.locator('.sb-item[data-panel="strategy"]').click();
    await expect(page.locator('#panel-strategy')).toHaveClass(/active/);
    await expect(page.locator('#scSymbols')).toBeVisible();
    await expect(page.locator('#scCompareBtn')).toBeVisible();
  });

  test('Ctrl+K 打开搜索浮层，Esc 关闭', async ({ page }) => {
    await page.keyboard.press('Control+k');
    await expect(page.locator('#searchOverlay')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.locator('#searchOverlay')).not.toBeVisible();
  });

  test('j/k 快捷键切换侧栏项', async ({ page }) => {
    const before = await page.locator('.sb-item.on').getAttribute('data-panel');
    await page.keyboard.press('j');
    const after = await page.locator('.sb-item.on').getAttribute('data-panel');
    expect(after).not.toBe(before);
  });

  test('分页容器与图表画布就位', async ({ page }) => {
    await expect(page.locator('#posPagination')).toBeAttached();
    await expect(page.locator('#tradePagination')).toBeAttached();
    await expect(page.locator('#signalPagination')).toBeAttached();
    await expect(page.locator('#equityCurveChart')).toBeAttached();
    await expect(page.locator('#accuracyTrendChart')).toBeAttached();
    await expect(page.locator('#correlationHeatmap')).toBeAttached();
    await expect(page.locator('#klineRangeContainer')).toBeAttached();
  });

  test('工具栏面包屑可见', async ({ page }) => {
    await expect(page.locator('.toolbar-breadcrumb')).toBeVisible();
  });
});
