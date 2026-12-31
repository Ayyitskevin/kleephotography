import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('A week-old unanswered attempt leaves review when a reminder is scheduled', async ({ page }, info) => {
  const root = '/admin/studio/prospects';
  const name = info.project.name + ' Hill & View';
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  await page.goto(root + '/new');
  await page.getByLabel('Business / venue').fill(name);
  await page.getByLabel('Where you found them').fill('Synthetic listing agent');
  await page.getByRole('button', { name: 'Check existing records' }).click();
  await page.getByRole('button', { name: 'Save prospect' }).click();
  await expect(page).toHaveURL(/\/prospects\/\d+/);

  await page.locator('summary').filter({ hasText: /^Record contact$/ }).click();
  const form = page.locator('[data-contact-form]');
  await form.locator('[name=channel]').selectOption('call');
  await form.locator('[name=outcome]').selectOption('voicemail');
  await form.locator('[name=occurred_on]').fill('2037-04-08');
  await form.getByRole('button', { name: 'Record contact' }).click();
  await expect(page.locator('#prospect-history summary')).toContainText('1 contact record');

  const board = root + '/board?q=' + encodeURIComponent(name);
  await page.goto(board);
  await page.getByRole('link', { name: 'Waiting 7+ days (1)' }).press('Enter');
  await expect(page.getByLabel('Find a prospect')).toHaveValue(name);
  await expect(page.locator('.sr-followup-row')).toContainText('Left voicemail');
  await scan(page, info, 'waiting-attempt');
  await page.getByRole('link', { name: 'Review attempt for ' + name }).press('Enter');
  await expect(page.locator('#review-business')).toBeFocused();
  await expect(page.locator('.sr-followup-recent')).toContainText('None recorded');
  await page.locator('input[name=title]').fill('Review the listing timeline');
  await page.locator('#schedule-due-date').fill('2037-04-17');
  await page.getByRole('button', { name: 'Schedule next action' }).click();
  await expect(page.getByRole('heading', { name: 'No eligible prospects in this queue' })).toBeVisible();
  await page.getByRole('link', { name: 'Back to queue' }).click();
  await expect(page.getByRole('heading', { name: 'No matching attempts' })).toBeVisible();
  await page.getByRole('link', { name: 'Upcoming', exact: true }).click();
  await expect(page.locator('.sr-followup-row')).toHaveCount(1);
  await expect(page.locator('.sr-followup-row')).toContainText('Review the listing timeline');
  await page.goto(board);
  await expect(page.getByRole('link', { name: /Waiting 7\+ days/ })).toHaveCount(0);
});
