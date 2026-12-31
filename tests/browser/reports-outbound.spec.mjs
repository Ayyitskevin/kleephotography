import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('Reports links backdated outreach to the right channel and prospect', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);

  // A dedicated report prospect, independent of the review and handoff journeys.
  const name = info.project.name + ' Reports Realty';
  const root = '/admin/studio/prospects';
  await page.goto(root + '/new');
  await page.locator('[name=business]').fill(name);
  await page.locator('[name=source]').fill('Synthetic listing');
  await page.getByRole('button', { name: 'Check existing records' }).click();
  await page.getByRole('button', { name: 'Save prospect' }).click();
  await expect(page).toHaveURL(/\/prospects\/\d+/);
  await page.locator('summary').filter({ hasText: /^Record contact$/ }).click();
  const form = page.locator('[data-contact-form]');
  await form.locator('[name=channel]').selectOption('call');
  await form.locator('[name=outcome]').selectOption('voicemail');
  await form.locator('[name=occurred_on]').fill('2036-08-14');
  await form.getByRole('button', { name: 'Record contact' }).click();
  await expect(page.locator('#prospect-history summary')).toContainText('1 contact record');

  await page.goto('/admin/reports');
  await page.getByRole('link', { name: 'Last year', exact: true }).click();
  const outbound = page.locator('#outbound');
  await outbound.getByRole('link', { name: /Phone call .*outgoing/ }).click();
  const detail = page.locator('#outbound-detail');
  const row = detail.getByRole('listitem').filter({ hasText: name });
  await expect(row).toContainText('2036-08-14');
  await expect(row).toContainText('Left voicemail');
  await scan(page, info, 'outbound-report');
  await row.getByRole('link', { name }).click();
  await expect(page.locator('#prospect-history[open]')).toContainText('2036-08-14');
});
