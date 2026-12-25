import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('outbound sales board: sequential 409 refusals, dismiss, move, focus, and peek', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);

  const tag = `${info.project.name} Kanban Bistro`;
  const phone = info.project.name.includes('mobile') ? '8285550142' : '8285550141';
  const email = info.project.name.includes('mobile') ? 'mobile@kanban.example' : 'desktop@kanban.example';

  await page.goto('/admin/studio/prospects/new');
  await page.getByLabel('Business / venue').fill(tag);
  await page.getByLabel('Contact name').fill('Jordan Lee');
  await page.getByLabel('Email').fill(email);
  await page.getByLabel('Phone').fill(phone);
  await page.getByLabel('Photography specialty').selectOption('fb');
  await page.getByLabel('Qualification').selectOption('unreviewed');
  await page.getByLabel('Where you found them').fill('Synthetic browser test');
  await page.getByRole('button', { name: 'Check existing records' }).click();
  await page.getByRole('button', { name: 'Save prospect' }).click();
  await expect(page).toHaveURL(/\/admin\/studio\/prospects\/\d+$/);

  await page.goto(`/admin/studio/prospects/board?q=${encodeURIComponent(tag)}`);
  await expect(page.getByRole('heading', { name: 'Outbound sales', exact: true })).toBeVisible();
  await expect(page.getByRole('link', { name: tag, exact: true })).toBeVisible();
  await scan(page, info, 'board-initial');

  // Open Quick actions peek and trigger two sequential DIFFERENT 409 refusals
  const summary = page.getByLabel(`Quick actions for ${tag}`);
  await summary.click();
  const moveSelect = page.getByLabel('Move on board');
  await expect(moveSelect).toBeVisible();
  await scan(page, info, 'board-peek-open');

  // Refusal 1: Handed off without a reviewed handoff
  await moveSelect.selectOption('handed_off');
  await page.getByRole('button', { name: 'Move', exact: true }).click();
  const alert = page.locator('#prospect-board-alert [role="alert"]');
  await expect(alert).toBeVisible();
  await expect(alert).toBeFocused();
  await expect(alert).toContainText('reviewed opportunity handoff');
  await expect(alert.getByRole('link', { name: /Start opportunity/ })).toBeVisible();
  await scan(page, info, 'board-refusal-1');

  // Refusal 2: Conversation without a logged reply must replace Refusal 1 (proves #prospect-board-alert survived)
  await moveSelect.selectOption('engaged');
  await page.getByRole('button', { name: 'Move', exact: true }).click();
  await expect(alert).toContainText('reported reply or live conversation');
  await expect(alert).toBeFocused();
  await expect(alert.getByRole('link', { name: /Log contact/ })).toBeVisible();

  // Dismiss clears the alert cleanly
  await alert.getByRole('button', { name: 'Dismiss', exact: true }).click();
  await expect(page.locator('#prospect-board-alert [role="alert"]')).toHaveCount(0);

  // Allowed move: Needs research -> Ready to pitch swaps board and moves keyboard focus to status
  await moveSelect.selectOption('ready');
  await page.getByRole('button', { name: 'Move', exact: true }).click();
  const status = page.locator('#prospect-board [role="status"]');
  await expect(status).toBeVisible();
  await expect(status).toContainText(`Moved ${tag} to Ready to pitch.`);
  await expect(status).toBeFocused();
  await expect(page.locator('#prospect-board-alert [role="alert"]')).toHaveCount(0);
  await scan(page, info, 'board-after-move');
});
