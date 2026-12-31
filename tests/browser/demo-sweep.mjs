import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

// Pages a phone or a screen reader has to get through, filled with demo data.
const MARKETING = ['/', '/portfolio', '/work', '/work/demo-ridge-02', '/real-estate', '/portraits',
  '/food-beverage', '/services', '/about', '/contact', '/book', '/book/re-listing', '/reels', '/press'];
const CLIENT = ['/i/demo-invoice-01', '/i/demo-invoice-02/receipt', '/i/demo-invoice-03',
  '/p/demo-proposal-open', '/p/demo-proposal-accepted', '/c/demo-contract', '/t/demo-testimonial'];
const BEHIND_A_PIN = ['/g/demo-sample-01', '/w/demo-workspace', '/portal/demo-portal'];
const ADMIN_DETAIL = ['/admin/galleries/1', '/admin/studio/clients/1',
  '/admin/studio/projects/1', '/admin/studio/invoices/3'];

async function sweep(page, info, path) {
  await test.step(path, async () => {
    const response = await page.goto(path);
    expect.soft(response.status(), path).toBe(200);
    await scan(page, info, path);
  });
}

test('marketing pages fit the screen and pass axe', async ({ page }, info) => {
  for (const path of MARKETING) await sweep(page, info, path);
});

test('client pages fit the screen and pass axe', async ({ page }, info) => {
  for (const path of CLIENT) await sweep(page, info, path);
  for (const path of BEHIND_A_PIN) {
    await sweep(page, info, path);
    const pin = page.locator('input[name="pin"]');
    await pin.fill('2468');
    await pin.press('Enter');
    await expect(pin).toHaveCount(0);
    await page.waitForLoadState();
    await scan(page, info, `${path} unlocked`);
  }
});

test('every admin page in the navigation fits the screen and passes axe', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('demo');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  await page.waitForLoadState();
  // Read the paths off the navigation, so a new page is covered without editing this file.
  const linked = await page.evaluate(() => [...document.querySelectorAll('.admin-nav a, dialog.sr-more a')]
    .map(a => new URL(a.href).pathname).filter(path => path.startsWith('/admin/')));
  const paths = [...new Set([...linked, ...ADMIN_DETAIL])];
  expect(paths.length, 'the navigation was found').toBeGreaterThan(25);
  for (const path of paths) await sweep(page, info, path);
});
