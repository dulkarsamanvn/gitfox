import type { Page, Route } from '@playwright/test';
import type { ReviewDetail, ReviewFinding, ReviewPage, ReviewSummary } from '../../src/api/reviews';

export const cors = {
  'access-control-allow-origin': '*',
  'access-control-allow-methods': 'GET, POST, OPTIONS',
  'access-control-allow-headers': 'Content-Type',
};
export const historyPattern = /\/api\/v1\/reviews(\?.*)?$/;
export const reviewId = '11111111-2222-4333-8444-555555555555';

export async function fulfill(route: Route, json: unknown, status = 200) {
  if (route.request().method() === 'OPTIONS') {
    await route.fulfill({ status: 204, headers: cors });
    return;
  }
  await route.fulfill({ status, json, headers: cors });
}

export function emptyPage(): ReviewPage {
  return { items: [], total: 0, limit: 10, offset: 0 };
}

/** Other specs only need history to load quietly. */
export async function mockEmptyHistory(page: Page) {
  await page.route(historyPattern, route => fulfill(route, emptyPage()));
}

function findingFixture(id: number, overrides: Partial<ReviewFinding> = {}): ReviewFinding {
  return {
    id: `00000000-0000-4000-8000-${String(id).padStart(12, '0')}`,
    severity: 'medium',
    category: 'bug',
    file_path: 'src/users.py',
    line: 1,
    title: `Finding ${id}`,
    explanation: 'The function returns None for an empty list.',
    evidence: '+return users[0] if users else None',
    suggestion: 'Raise a clear error instead.',
    confidence: 'medium',
    ...overrides,
  };
}

export function reviewSummary(overrides: Partial<ReviewSummary> = {}): ReviewSummary {
  return {
    id: reviewId,
    pr_url: 'https://github.com/example/project/pull/42',
    owner: 'example',
    repository: 'project',
    pr_number: 42,
    title: 'Guard empty user lists',
    status: 'completed',
    files_seen: 3,
    files_reviewed: 2,
    files_skipped: 1,
    findings_count: 3,
    model: 'anthropic:claude-test',
    error_code: null,
    created_at: '2026-12-03T10:00:00Z',
    started_at: '2026-12-03T10:00:01Z',
    completed_at: '2026-12-03T10:00:30Z',
    ...overrides,
  };
}

export function reviewDetail(overrides: Partial<ReviewDetail> = {}): ReviewDetail {
  const findings = overrides.findings ?? [
    findingFixture(1, { severity: 'critical', title: 'Crash on empty input', line: 1 }),
    findingFixture(2, { severity: 'medium', title: 'Unclear return value', line: null, category: 'maintainability' }),
    findingFixture(3, { severity: 'low', title: 'Rename variable', file_path: 'frontend/profile name.tsx', line: 1 }),
  ];
  return {
    ...reviewSummary({ findings_count: findings.length, ...overrides }),
    summary: 'Three issues in the selected changes.',
    base_sha: 'a'.repeat(40),
    head_sha: 'b'.repeat(40),
    files: [
      { path: 'src/users.py', status: 'modified', additions: 1, deletions: 1, reviewed: true, skip_reason: null },
      { path: 'frontend/profile name.tsx', status: 'renamed', additions: 1, deletions: 1, reviewed: true, skip_reason: null },
      { path: 'logo.png', status: 'modified', additions: 0, deletions: 0, reviewed: false, skip_reason: 'binary_file' },
    ],
    findings,
    ...overrides,
  };
}
