import { expect } from '@playwright/test';
import { test, scan } from './helpers.mjs';

test('Home surfaces due prospects, separates cap from total, and keeps deck navigation read-only', async ({ page }, info) => {
  await page.goto('/admin/login');
  await page.getByLabel('Password', { exact: true }).fill('test-pw');
  await page.getByRole('button', { name: 'Take the deck' }).click();
  await expect(page).toHaveURL(/\/admin\/home$/);

  // Hero must not claim a quiet morning while prospects are due.
  await expect(page.locator('.v4-summary')).not.toContainText('Inbox clear, nothing owed');
  await expect(page.locator('.v4-summary')).toContainText('prospect follow-up');

  // A late local visit has its own calendar day, even before linking the job.
  await expect(page.locator('.v4-summary')).toContainText('1 confirmed visit');
  const visit = page.locator('.sr-daystrip').getByRole('link', { name: /Listing photos/ });
  await expect(visit).toContainText('APR 16');
  await expect(visit).toContainText('8:00 PM EDT');
  await expect(visit).toContainText('Property address missing');
  await expect(visit).toHaveAttribute('href', /\/admin\/scheduling\/booking\/\d+\/link$/);

  // On deck stays capped at 8 cards while the summary reports all eligible due prospects (> 8).
  const deck = page.locator('.sr-ondeck');
  const cards = deck.locator('.sr-deckcard[data-deck-lane="prospect"]');
  await expect(cards).toHaveCount(8);

  const dueLink = deck.locator('.sr-deck-prospects-due');
  const dueText = (await dueLink.textContent()) || '';
  const dueMatch = dueText.match(/(\d+)\s+due prospect/);
  expect(dueMatch, `expected total due count in "${dueText}"`).not.toBeNull();
  expect(Number(dueMatch[1])).toBeGreaterThan(8);
  await expect(dueLink).toHaveAttribute('href', '/admin/studio/prospects/follow-ups?filter=due');

  const heldLink = deck.locator('.sr-deck-prospects-held');
  await expect(heldLink).toHaveAttribute('href', '/admin/studio/prospects/follow-ups?filter=held');

  // Prospect cards carry no snooze button.
  await expect(cards.first().locator('form.sr-deckcard-snooze')).toHaveCount(0);

  if (info.project.name === 'mobile') {
    // Phone deck hint must never label a prospect card swipe as "done" or "snooze".
    const hint = deck.locator('[data-deck-hint]');
    await expect(hint).toBeVisible();
    await expect(hint).not.toContainText(/done/i);
    await expect(hint).not.toContainText(/snooze/i);
    await expect(hint).toContainText('Review');

    // Skipping only browses cards; due count does not drop after reload.
    await deck.getByRole('button', { name: /Skip/ }).click();
    await expect(deck.locator('[data-deck-count]')).toHaveText('2 of 8');

    // After scrolling to tap Skip, the next card's title must be uncovered at its own coordinates.
    const topCheck = await deck.locator('.sr-deckcard.is-current .sr-deckcard-title').evaluate((el) => {
      const rect = el.getBoundingClientRect();
      const x = rect.left + rect.width / 2;
      const y = rect.top + rect.height / 2;
      const hit = document.elementFromPoint(x, y);
      return {
        top: Math.round(rect.top),
        ok: Boolean(hit && (hit === el || el.contains(hit))),
        hitTag: hit ? `${hit.tagName.toLowerCase()}.${hit.className}` : null,
      };
    });
    expect(topCheck.ok, `title at y=${topCheck.top} covered by ${topCheck.hitTag}`).toBe(true);

    await page.reload();
    await expect(deck.locator('.sr-deck-prospects-due')).toContainText(`${dueMatch[1]} due prospect`);
  }

  await scan(page, info, 'home-due-prospects');

  // Clicking Review opens the corresponding record in the due guided review queue.
  const firstCard = cards.first();
  const business = ((await firstCard.locator('.sr-deckcard-title').textContent()) || '').trim();
  const reviewLink = firstCard.locator('.sr-deckcard-go');
  await expect(reviewLink).toHaveText('Review');
  await reviewLink.click();
  await expect(page).toHaveURL(/\/admin\/studio\/prospects\/review-work\?review=due&prospect_id=\d+/);
  await expect(page.getByRole('heading', { name: business, exact: true })).toBeVisible();
});
