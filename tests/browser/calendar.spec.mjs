import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('Calendar keeps the late local visit and opens both shoots for a listing', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);

  await page.goto('/admin/calendar');
  const visit = page.getByRole('link', { name: /Apr 16 · 20:00 Listing photos/ });
  await expect(visit).toBeVisible();
  await expect(visit).toHaveAttribute('href', /\/admin\/scheduling\/booking\/\d+\/link$/);
  await scan(page, info, 'calendar-month');
  await page.getByRole('link', { name: 'Next month' }).press('Enter');
  await expect(page.getByRole('heading', { name: 'May 2037' })).toBeVisible();
  await page.getByRole('link', { name: 'This month' }).click();
  await expect(visit).toBeVisible();

  await page.goto('/admin/calendar?year=2099&month=5');
  const times = page.locator('.cal-event').filter({ hasText: info.project.name + ' Existing opportunity' });
  await expect(times).toHaveCount(2);
  await expect(times.first()).toContainText('10:00');
  await expect(times.last()).toContainText('19:00');
  await scan(page, info, 'calendar-two-visits');
  expect(await times.first().getAttribute('href')).not.toEqual(await times.last().getAttribute('href'));
  await times.last().press('Enter');
  await expect(page).toHaveURL(/\/projects\/\d+#visit-\d+$/);
  const second = page.locator('.sr-job details[open] [id^="visit-"]');
  await expect(second).toBeInViewport();
  await expect(second).toContainText('7:00 PM EDT');
});
