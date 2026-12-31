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

test('The later listing visit opens its own prep task', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  const project = info.project.name === 'desktop' ? 1 : 2;
  await page.goto('/admin/studio/projects/' + project);
  const workspace = page.locator('.sr-job');
  await expect(workspace.getByRole('link', { name: /Open prep task/ })).toHaveCount(0);
  await page.getByRole('link', { name: /Review workflow/ }).click();
  await page.getByRole('button', { name: 'Enable workflow' }).click();
  await expect(page.getByRole('button', { name: 'Pause workflow' })).toBeVisible();
  await page.getByRole('link', { name: 'Project', exact: true }).click();
  const first = workspace.getByRole('link', { name: /Review prep task/ });
  await expect(first).toBeVisible();
  const later = workspace.locator('details').filter({ hasText: '7:00 PM' });
  await expect(later.locator('summary')).toContainText('Check listing details');
  await later.locator('summary').press('Enter');
  await expect(later).toContainText('property address, access or parking notes, on-site contact');
  const task = later.getByRole('link', { name: /Open prep task/ });
  const href = await task.getAttribute('href');
  expect(href).toMatch(/^\/admin\/tasks#task-\d+$/);
  expect(href).not.toBe(await first.getAttribute('href'));
  await task.press('Enter');
  await expect(page.locator(href.slice(href.indexOf('#')))).toContainText('Confirm property access');
});

test('From project activity, inspect the exact gallery attempt without retrying it', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  const project = info.project.name === 'desktop' ? 1 : 2;
  const writes = [];
  page.on('request', request => {
    if (request.method() === 'POST') writes.push(request.url());
  });
  await page.goto('/admin/studio/projects/' + project);
  const entry = page.locator('.timeline-gallery');
  await expect(entry).toHaveCount(1);
  await expect(entry).toContainText('Proofing email · Second visit · Outcome unknown');
  await entry.getByRole('link', { name: 'View attempt' }).press('Enter');
  await expect(page).toHaveURL(/#gallery-email-\d+$/);
  const target = page.locator('li:target');
  await expect(target).toBeInViewport();
  await expect(target).toContainText('Apr 14, 2037 · 9:00 PM EDT');
  await expect(target).toContainText('Check sent mail before resending.');
  expect(writes).toEqual([]);
});

test('Client activity opens the originating session and returns to the feed', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);
  const number = info.project.name === 'desktop' ? 1 : 2;
  await page.goto('/admin/studio/clients/' + number);
  await page.getByRole('link', { name: 'Activity', exact: true }).press('Enter');
  await expect(page.locator('#activity')).toBeFocused();
  const row = page.locator('.timeline-email').filter({ hasText: 'Session planning' });
  await expect(row).toContainText('Feb 28, 2037 · 8:00 PM EST');
  const session = row.getByRole('link', { name: 'Project #' + number + ' · ' + info.project.name + ' Existing opportunity' });
  await expect(session).toHaveAttribute('href', '/admin/studio/projects/' + number + '#project-activity');
  await session.press('Enter');
  await expect(page.locator('#project-activity')).toBeInViewport();
  await expect(page.locator('.timeline-email')).toContainText('Session planning');
  await page.goBack();
  await expect(page).toHaveURL(/\/clients\/\d+#activity$/);
  await expect(session).toBeInViewport();
});
