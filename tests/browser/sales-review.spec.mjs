import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('Find a quiet project, check the visit and return to the same sales review', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  const posts = [];
  page.on('request', request => {
    if (request.method() === 'POST') posts.push(request.url());
  });
  await page.goto('/admin/studio');
  await page.getByRole('link', { name: /Review all \d+ opportunit/ }).press('Enter');
  const search = page.getByRole('searchbox', { name: 'Project, client or company' });
  const query = info.project.name + ' Existing Studio';
  await search.fill(query);
  await page.getByRole('combobox', { name: 'Stage' }).selectOption('consultation_call');
  await page.getByRole('button', { name: 'Search', exact: true }).press('Enter');
  await expect(page.getByRole('heading', { name: /1 opportunity/ })).toBeVisible();
  const row = page.locator('.stu-review li');
  await expect(row).toHaveCount(1);
  await expect(row).toContainText('Confirmed · May 8, 2099 · 10:00 AM EDT');
  await expect(row).toContainText('No client activity recorded');
  await scan(page, info, 'sales-review-results');
  const filtered = page.url();
  await row.getByRole('link', { name: info.project.name + ' Existing opportunity' }).press('Enter');
  await expect(page.locator('#job-heading')).toBeInViewport();
  await page.goBack();
  await expect(page).toHaveURL(filtered);
  await expect(search).toHaveValue(query);
  await expect(page.getByRole('combobox', { name: 'Stage' })).toHaveValue('consultation_call');
  await page.getByRole('link', { name: 'Clear filters' }).click();
  await expect(search).toHaveValue('');
  await expect(page.locator('.stu-review li')).toHaveCount(2);
  expect(posts).toEqual([]);
});
