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

  // Refusal 2: On hold must replace Refusal 1 (proves #prospect-board-alert survived)
  await moveSelect.selectOption('on_hold');
  await page.getByRole('button', { name: 'Move', exact: true }).click();
  await expect(alert).toContainText('requires a reason in Outreach preferences');
  await expect(alert).toBeFocused();
  await expect(alert.getByRole('link', { name: /Outreach preferences/ })).toBeVisible();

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

  // Moving to Outreach sent asks what happened instead of refusing; Escape records nothing.
  await page.getByLabel(`Quick actions for ${tag}`).click();
  await page.getByLabel('Move on board').selectOption('contacted');
  await page.getByRole('button', { name: 'Move', exact: true }).click();
  const log = page.getByRole('dialog', { name: `What happened with ${tag}?` });
  await expect(log).toBeVisible();
  await expect(log.getByRole('heading')).toBeFocused();
  await scan(page, info, 'board-log-open');
  await page.keyboard.press('Escape');
  await expect(log).toBeHidden();
  const lane = key => page.locator(`.pb-col[data-lane="${key}"]`).getByRole('link', { name: tag, exact: true });
  await expect(lane('ready')).toBeVisible();

  // A refused save keeps every entry and says why, in place.
  await page.getByRole('link', { name: 'Log contact', exact: true }).click();
  await log.getByLabel('What happened').selectOption('no_email');
  await expect(log.getByLabel('When')).toHaveValue('');
  await log.getByLabel('When').selectOption({ index: 4 });
  await log.getByLabel('Notes, if useful').fill('Asked for <prices>');
  await log.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(log.getByRole('alert')).toBeFocused();
  await expect(log.getByRole('alert')).toContainText('so a next step cannot be added');
  await expect(log.getByLabel('Notes, if useful')).toHaveValue('Asked for <prices>');
  await scan(page, info, 'board-log-refused');

  // Corrected, one save records the contact, sets the next step and moves the card.
  await log.getByLabel('What happened').selectOption('emailed');
  await log.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(log).toHaveCount(0);
  await expect(status).toContainText(`${tag} is now under Outreach sent. Next: Follow up,`);
  await expect(status).toBeFocused();
  await expect(lane('contacted')).toBeVisible();
  await expect(page.locator('.pb-card').filter({ hasText: tag })).toContainText('Follow up ·');
  await scan(page, info, 'board-after-log');

  // With a step pending, the next-step boxes are off until "Done, set the next one".
  await page.getByLabel(`Quick actions for ${tag}`).click();
  await page.getByRole('link', { name: 'Log contact', exact: true }).click();
  await expect(log.getByLabel('Keep it')).toBeChecked();
  await expect(log.getByLabel('Next step', { exact: true })).toBeDisabled();
  await expect(log.getByLabel('When')).toHaveValue('');
  await log.getByLabel('Done, set the next one below').check();
  await expect(log.getByLabel('When')).not.toHaveValue('');
  await log.getByLabel('Next step', { exact: true }).fill('Send the lunch quote');
  await log.getByLabel('What happened').selectOption('they_emailed');
  await log.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(status).toContainText('In conversation. Next: Send the lunch quote,');

  // A no switches it back off, and the save goes through first time.
  await page.getByLabel(`Quick actions for ${tag}`).click();
  await page.getByRole('link', { name: 'Log contact', exact: true }).click();
  await log.getByLabel('Done, set the next one below').check();
  await log.getByLabel('What happened').selectOption('no_call');
  await expect(log.getByLabel('Done, nothing next')).toBeChecked();
  await expect(log.getByLabel('When')).toBeDisabled();
  await log.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(status).toContainText('Closed / Not fit.');
  await expect(lane('closed')).toBeVisible();
});
