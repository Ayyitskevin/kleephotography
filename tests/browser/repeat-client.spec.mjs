import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('Repeat client can review both shoots before starting a separate job', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);

  // server.py seeds the desktop and mobile clients, in that order.
  const client = info.project.name === 'desktop' ? 1 : 2;
  const title = info.project.name + ' Existing opportunity';
  await page.goto('/admin/studio/clients/' + client);
  const row = page.getByRole('row').filter({ hasText: title });
  await expect(row).toContainText('May 8, 2099 · 10:00 AM EDT');
  await expect(row).toContainText('1 more confirmed');
  await page.getByRole('link', { name: /New project for this client/ }).click();
  await expect(page.getByRole('listitem').filter({ hasText: title })).toContainText('1 more confirmed');
  await expect(page.getByLabel('Project title')).toHaveValue('');
  await scan(page, info, 'repeat-client-choice');

  await page.getByRole('link', { name: title, exact: true }).press('Enter');
  await expect(page).toHaveURL(/\/projects\/\d+#job-heading$/);
  await expect(page.locator('.sr-job')).toContainText('7:00 PM');
  await page.goBack();
  await page.getByRole('link', { name: /Start a separate project/i }).click();
  await expect(page.locator('#separate-job')).toBeFocused();
  await expect(page.getByLabel('Project title')).toHaveValue('');
});
