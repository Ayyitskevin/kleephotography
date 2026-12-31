import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('Manual reply starters preserve typing, undo only their insertion and stay with the thread', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  const posts = [];
  page.on('request', request => {
    if (request.method() === 'POST') posts.push(request.url());
  });
  await page.goto('/admin/inbox?tab=archived&sel=901');
  const editor = page.getByRole('textbox', { name: 'Reply text' });
  await page.getByText('Draft a reply', { exact: true }).press('Enter');
  await expect(page.getByRole('button', { name: 'Send reply' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Target date' })).toHaveCount(0);
  const own = 'Hi there!\n\n';
  await editor.fill(own);
  const add = page.getByRole('button', { name: 'Listing priorities' });
  await add.press('Enter');
  await expect(editor).toBeFocused();
  const combined = own + 'Which spaces or features should I highlight in the listing?';
  await expect(editor).toHaveValue(combined);
  await add.click();
  await expect(editor).toHaveValue(combined);
  const undo = page.getByRole('button', { name: 'Undo insertion' });
  await undo.press('Enter');
  await expect(editor).toHaveValue(own);
  await add.click();
  await editor.press('End');
  await editor.pressSequentially(' Thank you');
  await expect(undo).toBeHidden();
  await expect(editor).toHaveValue(combined + ' Thank you');
  await page.getByRole('button', { name: 'Select text to copy' }).click();
  await expect(editor).toBeFocused();
  expect(await editor.evaluate(box => box.value.slice(box.selectionStart, box.selectionEnd)))
    .toBe(combined + ' Thank you');
  await scan(page, info, 'manual-reply');
  await page.goto('/admin/inbox?tab=archived&sel=902');
  await page.getByText('Draft a reply', { exact: true }).click();
  await expect(editor).toHaveValue('');
  await expect(add).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Portrait style' })).toBeVisible();
  expect(posts).toEqual([]);
});

test('Stale Inbox links offer the original conversation without opening a substitute', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  await page.goto('/admin/inbox?tab=archived&sel=999999&offset=100');
  await expect(page.locator('.ib-recovery')).toContainText('no longer available');
  await expect(page.locator('.ib-row')).toHaveCount(2);
  await expect(page.locator('[data-inbox-editor], .ib-context, .ib-row.is-active')).toHaveCount(0);

  await page.goto('/admin/inbox?tab=bookings&sel=901');
  const recovery = page.getByRole('link', { name: 'Open in Archived' });
  await expect(recovery).toBeVisible();
  await expect(page.locator('[data-inbox-editor], .ib-context')).toHaveCount(0);
  await scan(page, info, 'inbox-thread-recovery');
  await recovery.press('Enter');
  await expect(page).toHaveURL(/\/inbox\?tab=archived&sel=901$/);
  await expect(page.locator('.ib-convo-name')).toContainText('Example Real Estate');
  await expect(page.locator('.ib-context')).toContainText('example-901@fixture.example');
  await page.goBack();
  await expect(recovery).toBeVisible();
});
