import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { previewFixture } from './fixtures/preview';
import {
  cors, emptyPage, fulfill, historyPattern, reviewDetail, reviewId, reviewSummary,
} from './fixtures/reviews';

const prUrl = 'https://github.com/example/project/pull/42';
const detailPattern = /\/api\/v1\/reviews\/[0-9a-f-]+$/;

test.beforeEach(async ({ page }) => {
  for (const path of ['/health', '/ready']) {
    await page.route(`**${path}`, route => route.fulfill({ json: { status: 'ok', database: 'ok' }, headers: cors }));
  }
  await page.route('**/api/v1/pull-requests/preview', route => fulfill(route, previewFixture()));
});

async function preview(page: Page) {
  await page.getByLabel('GitHub pull request URL', { exact: true }).fill(prUrl);
  await page.getByRole('button', { name: 'Preview PR', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Run AI review' })).toBeVisible();
}

test('runs a review from the preview, polls until complete, and shows findings', async ({ page }) => {
  let started = false;
  let finished = false;
  let polls = 0;
  await page.route(historyPattern, async route => {
    if (route.request().method() === 'GET') {
      return fulfill(route, started
        ? { items: [reviewSummary({ status: finished ? 'completed' : 'running' })], total: 1, limit: 10, offset: 0 }
        : emptyPage());
    }
    expect(route.request().postDataJSON()).toEqual({ pr_url: prUrl });
    started = true;
    return fulfill(route, { id: reviewId, status: 'pending', pr_url: prUrl }, 202);
  });
  await page.route(detailPattern, route => {
    polls++;
    return fulfill(route, finished
      ? reviewDetail()
      : reviewDetail({ status: 'running', files_reviewed: 0, files_skipped: 0, files: [], findings: [], findings_count: 0, summary: null, model: null }));
  });

  await page.goto('/');
  await expect(page.getByText('No reviews yet.')).toBeVisible();
  await preview(page);
  await page.getByRole('button', { name: 'Run AI review' }).click();

  const report = page.locator('section.review-report');
  await expect(report.getByText('Reviewing the selected changes…')).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`#review=${reviewId}$`));
  // The report keeps polling while running; finish only after another poll.
  const pollsWhileRunning = polls;
  await expect.poll(() => polls, { timeout: 6_000 }).toBeGreaterThan(pollsWhileRunning);
  finished = true;

  await expect(report.getByText('Three issues in the selected changes.')).toBeVisible({ timeout: 8_000 });
  await expect(report.getByText('AI findings can be wrong or incomplete')).toBeVisible();
  await expect(report.locator('.review-status')).toHaveText('Completed');
  const titles = report.locator('.finding h4');
  await expect(titles).toHaveText(['Crash on empty input', 'Unclear return value', 'Rename variable']);
  await expect(report.getByLabel('Evidence for Crash on empty input')).toContainText('+return users[0] if users else None');
  await expect(report.getByRole('link', { name: 'src/users.py:1' })).toHaveAttribute(
    'href', `https://github.com/example/project/blob/${'b'.repeat(40)}/src/users.py#L1`,
  );
  await expect(report.getByRole('link', { name: 'frontend/profile name.tsx:1' })).toHaveAttribute(
    'href', `https://github.com/example/project/blob/${'b'.repeat(40)}/frontend/profile%20name.tsx#L1`,
  );
  await expect(report.getByRole('link', { name: 'src/users.py', exact: true })).toHaveAttribute('href', /src\/users\.py$/);

  const filters = report.getByRole('group', { name: 'Filter findings by severity' });
  await expect(filters.getByRole('button', { name: /High/ })).toBeDisabled();
  await filters.getByRole('button', { name: /Critical/ }).click();
  await expect(titles).toHaveText(['Crash on empty input']);
  await filters.getByRole('button', { name: /All/ }).click();
  await expect(titles).toHaveCount(3);

  await report.locator('summary').filter({ hasText: 'Files (3)' }).click();
  await expect(report).toContainText('Binary file type');

  const history = page.getByRole('region', { name: 'Recent reviews' });
  await expect(history.getByRole('button', { name: /Guard empty user lists/ })).toContainText('3 findings');
  await expect(history.getByRole('button', { name: /Guard empty user lists/ })).toHaveAttribute('aria-current', 'true');
});

test('shows why a review could not start and keeps the preview', async ({ page }) => {
  await page.route(historyPattern, route => route.request().method() === 'GET'
    ? fulfill(route, emptyPage())
    : fulfill(route, { detail: { code: 'llm_not_configured', message: 'raw server text' } }, 422));
  await page.goto('/');
  await preview(page);
  await page.getByRole('button', { name: 'Run AI review' }).click();
  await expect(page.getByRole('alert')).toHaveText('Choose a model in the LLM settings before running a review.');
  await expect(page).not.toHaveURL(/#review=/);
});

test('disables the review when no files were selected', async ({ page }) => {
  const fixture = previewFixture();
  const empty = {
    ...fixture,
    metadata: { ...fixture.metadata, changed_files: 1 },
    selection: { selected: [], skipped: fixture.selection.skipped, files_seen: 1, files_selected: 0, files_skipped: 1, patch_chars: 0 },
  };
  await page.route('**/api/v1/pull-requests/preview', route => fulfill(route, empty));
  await page.route(historyPattern, route => fulfill(route, emptyPage()));
  await page.goto('/');
  await preview(page);
  await expect(page.getByRole('button', { name: 'Run AI review' })).toBeDisabled();
  await expect(page.getByText('nothing to send for AI review')).toBeVisible();
});

test('shows a failed review with its reason', async ({ page }) => {
  await page.route(historyPattern, route => fulfill(route, emptyPage()));
  await page.route(detailPattern, route => fulfill(route, reviewDetail({
    status: 'failed', error_code: 'llm_rate_limited', summary: null, files: [], findings: [],
    findings_count: 0, files_seen: 0, files_reviewed: 0, files_skipped: 0,
  })));
  await page.goto(`/#review=${reviewId}`);
  await expect(page.getByRole('alert')).toContainText('rate limit was reached');
  await expect(page.locator('.review-status')).toHaveText('Failed');
});

test('opens reports from history, closes them, and pages through history', async ({ page }) => {
  const items = Array.from({ length: 12 }, (_, i) => reviewSummary({
    id: `11111111-2222-4333-8444-${String(i).padStart(12, '0')}`,
    title: `Review ${i}`, pr_number: i + 1,
    pr_url: `https://github.com/example/project/pull/${i + 1}`,
  }));
  await page.route(historyPattern, route => {
    const offset = Number(new URL(route.request().url()).searchParams.get('offset'));
    return fulfill(route, { items: items.slice(offset, offset + 10), total: 12, limit: 10, offset });
  });
  await page.route(detailPattern, route => {
    const id = route.request().url().split('/').pop()!;
    const item = items.find(i => i.id === id)!;
    return fulfill(route, reviewDetail({ ...item, findings: [], findings_count: 0 }));
  });

  await page.goto('/');
  const history = page.getByRole('region', { name: 'Recent reviews' });
  await expect(history.getByText('1–10 of 12')).toBeVisible();
  await history.getByRole('button', { name: 'Older' }).click();
  await expect(history.getByText('11–12 of 12')).toBeVisible();
  await history.getByRole('button', { name: /Review 11/ }).click();

  await expect(page.getByRole('heading', { name: 'Review 11', level: 2 })).toBeVisible();
  await expect(page.getByText('No grounded issues were found')).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`#review=${items[11].id}$`));

  await page.getByRole('button', { name: 'Close report' }).click();
  await expect(page.getByRole('heading', { name: 'Review 11', level: 2 })).toHaveCount(0);
  await expect(page).not.toHaveURL(/#review=/);
  await page.goBack();
  await expect(page.getByRole('heading', { name: 'Review 11', level: 2 })).toBeVisible();
});

test('rejects malformed review data without rendering it', async ({ page }) => {
  await page.route(historyPattern, route => fulfill(route, emptyPage()));
  await page.route(detailPattern, route => fulfill(route, {
    ...reviewDetail(), findings: [{ ...reviewDetail().findings[0], severity: 'catastrophic' }],
  }));
  await page.goto(`/#review=${reviewId}`);
  await expect(page.getByRole('alert')).toHaveText('Loading the review returned an unexpected response.Try again');
  await expect(page.getByText('Crash on empty input')).toHaveCount(0);
});

test('ignores invalid review links and reports history errors', async ({ page }) => {
  let detailRequests = 0;
  await page.route(detailPattern, route => { detailRequests++; return fulfill(route, reviewDetail()); });
  await page.route(historyPattern, route => fulfill(route, { detail: { code: 'database_unavailable', message: 'x' } }, 503));
  await page.goto('/#review=../../etc/passwd');
  await expect(page.getByRole('alert')).toHaveText('Review storage is unavailable. Check the database and try again.');
  expect(detailRequests).toBe(0);
});

test('report fits a phone-width screen', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 800 });
  await page.route(historyPattern, route => fulfill(route, { items: [reviewSummary()], total: 1, limit: 10, offset: 0 }));
  await page.route(detailPattern, route => fulfill(route, reviewDetail()));
  await page.goto(`/#review=${reviewId}`);
  await expect(page.locator('.finding')).toHaveCount(3);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
});
