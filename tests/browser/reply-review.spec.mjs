import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('Review a reported reply from the board and record the answer manually', async ({ page }, info) => {
  const root = '/admin/studio/prospects';
  const name = info.project.name + ' Ridge & Valley';
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  await page.goto(root + '/new');
  await page.getByLabel('Business / venue').fill(name);
  await page.getByLabel('Where you found them').fill('Synthetic property tour');
  await page.getByRole('button', { name: 'Check existing records' }).click();
  await page.getByRole('button', { name: 'Save prospect' }).click();
  await expect(page).toHaveURL(/\/prospects\/\d+/);

  async function logContact(direction, outcome) {
    await page.locator('summary').filter({ hasText: /^Record contact$/ }).click();
    const form = page.locator('[data-contact-form]');
    await form.locator('[name=direction]').selectOption(direction);
    await form.locator('[name=channel]').selectOption('email');
    await form.locator('[name=outcome]').selectOption(outcome);
    await form.getByRole('button', { name: 'Record contact' }).click();
  }
  await logContact('in', 'reply_received');
  await expect(page.locator('#prospect-history summary')).toContainText('1 contact record');
  const board = root + '/board?q=' + encodeURIComponent(name);
  await page.goto(board);
  await page.getByRole('link', { name: 'Replies to review (1)' }).click();
  await expect(page.getByLabel('Find a prospect')).toHaveValue(name);
  await expect(page.locator('.sr-followup-row')).toContainText('Received a reply');
  await expect(page.locator('.sr-followup-recent')).toContainText('2037-04-15 · today');
  await scan(page, info, 'replies-to-review');
  await page.getByRole('link', { name: 'Review reply for ' + name }).press('Enter');
  await expect(page.locator('#review-business')).toBeFocused();
  await expect(page.getByRole('link', { name: 'Back to queue' })).toHaveAttribute('href', /filter=replies/);
  await logContact('out', 'sent');
  await expect(page.getByRole('heading', { name: 'No eligible prospects in this queue' })).toBeVisible();
  await page.getByRole('link', { name: 'Back to queue' }).click();
  await expect(page.getByRole('heading', { name: 'No matching replies' })).toBeVisible();
  await page.goto(board);
  await expect(page.getByRole('link', { name: /Replies to review/ })).toHaveCount(0);
  await page.getByLabel('Quick actions for ' + name).click();
  await expect(page.locator('.pb-peek-facts')).toContainText('2037-04-15 · today');
  await expect(page.getByLabel('Set a next step')).toHaveValue('Follow up on the conversation');
  await scan(page, info, 'reply-after-outgoing');
});

test('Drafting explains missing details and only offers the saved recipient channel', async ({ page }, info) => {
  const name = info.project.name + ' Fieldstone';
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  await page.goto('/admin/studio/prospects/new');
  await page.getByLabel('Business / venue').fill(name);
  await page.getByLabel('Where you found them').fill('Synthetic referral');
  await page.getByRole('button', { name: 'Check existing records' }).click();
  await page.getByRole('button', { name: 'Save prospect' }).click();
  await expect(page).toHaveURL(/\/prospects\/\d+/);
  await page.getByRole('link', { name: 'Message drafts', exact: true }).click();
  const prepare = page.getByRole('button', { name: 'Prepare draft' });
  const channel = page.getByRole('combobox', { name: 'Channel' });
  await expect(prepare).toBeDisabled();
  await expect(channel).toBeDisabled();
  await expect(page.getByText(/Add an email address or phone number/)).toBeVisible();
  await scan(page, info, 'no-recipient');
  await page.getByRole('link', { name: 'Review prospect', exact: true }).click();
  await page.getByLabel('Email', { exact: true }).fill(info.project.name + '-fieldstone@fixture.example');
  await page.getByRole('button', { name: 'Save changes' }).click();
  await expect(page.getByLabel('Email', { exact: true })).toHaveValue(/fieldstone/);
  await page.getByRole('link', { name: 'Message drafts', exact: true }).click();
  await expect(prepare).toBeEnabled();
  await expect(channel).toHaveValue('email');
  await expect(channel.locator('option')).toHaveCount(1);
  await expect(page.getByText('No saved drafts yet.')).toBeVisible();
});
