import axios from 'axios';
import { apiClient } from './client';
import { errorMessages as githubMessages, normalizePrUrl, skipReasons } from './pullRequests';

export const severities = ['critical', 'high', 'medium', 'low', 'info'] as const;
export type Severity = (typeof severities)[number];
const categories = ['bug', 'security', 'performance', 'maintainability'] as const;
const confidences = ['high', 'medium', 'low'] as const;
const statuses = ['pending', 'running', 'completed', 'failed'] as const;
export type ReviewStatus = (typeof statuses)[number];

export type ReviewFinding = {
  id: string;
  severity: Severity;
  category: (typeof categories)[number];
  file_path: string;
  line: number | null;
  title: string;
  explanation: string;
  evidence: string;
  suggestion: string;
  confidence: (typeof confidences)[number];
};
export type ReviewFile = {
  path: string;
  status: string;
  additions: number;
  deletions: number;
  reviewed: boolean;
  skip_reason: keyof typeof skipReasons | null;
};
export type ReviewSummary = {
  id: string;
  pr_url: string;
  owner: string;
  repository: string;
  pr_number: number;
  title: string | null;
  status: ReviewStatus;
  files_seen: number;
  files_reviewed: number;
  files_skipped: number;
  findings_count: number;
  model: string | null;
  error_code: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
};
export type ReviewDetail = ReviewSummary & {
  summary: string | null;
  base_sha: string | null;
  head_sha: string | null;
  files: ReviewFile[];
  findings: ReviewFinding[];
};
export type ReviewPage = { items: ReviewSummary[]; total: number; limit: number; offset: number };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const SHA = /^[0-9a-f]{40}$/;

const messages: Record<string, string> = {
  ...githubMessages,
  review_busy: 'Too many reviews are running. Wait for one to finish, then try again.',
  review_rate_limited: 'You have reached the hourly review limit. Try again later.',
  reviews_local_only: 'Reviews are available only from the computer running GitFox.',
  review_not_found: 'This review was not found. It may have been removed.',
  database_not_configured: 'Review storage is not configured on the server.',
  database_unavailable: 'Review storage is unavailable. Check the database and try again.',
  database_error: 'Review storage failed. Please try again.',
  llm_not_configured: 'Choose a model in the LLM settings before running a review.',
  llm_key_missing: 'Add an API key for the selected provider in the LLM settings.',
  llm_config_unavailable: 'The server could not load the LLM settings.',
};

// Reasons a stored review failed, shown on the report.
export const failureMessages: Record<string, string> = {
  ...messages,
  llm_auth_failed: 'The model provider rejected the API key.',
  llm_access_denied: 'The API key does not have access to the selected model.',
  llm_model_not_found: 'The selected model was not found for this API key.',
  llm_request_rejected: 'The model provider rejected the review request.',
  llm_request_too_large: 'The changes were too large for the model provider.',
  llm_rate_limited: 'The model provider’s rate limit was reached. Try again later.',
  llm_timeout: 'The model took too long to respond.',
  llm_unavailable: 'The model provider could not be reached.',
  llm_invalid_response: 'The model provider returned an unexpected response.',
  llm_refused: 'The model declined to review these changes.',
  llm_output_truncated: 'The model stopped before finishing the review.',
  llm_input_too_large: 'The selected changes exceed the review token budget. Review a smaller pull request or raise LLM_MAX_INPUT_TOKENS.',
  invalid_review_output: 'The model’s review did not match the expected format.',
  review_interrupted: 'The server restarted before this review finished.',
  review_cancelled: 'The review was cancelled when the server stopped.',
  internal_error: 'An unexpected server error stopped this review.',
};

export function failureMessage(code: string | null): string {
  return (code && failureMessages[code]) || 'The review could not be completed.';
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}
function text(value: unknown, max = 4096): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= max;
}
function optionalText(value: unknown, max = 4096): boolean {
  return value === null || text(value, max);
}
function oneOf<T extends string>(list: readonly T[], value: unknown): value is T {
  return typeof value === 'string' && (list as readonly string[]).includes(value);
}
function timestamp(value: unknown): boolean {
  return typeof value === 'string' && !Number.isNaN(Date.parse(value));
}

function summary(value: unknown): value is ReviewSummary {
  if (!record(value)) return false;
  return typeof value.id === 'string' && UUID.test(value.id)
    && typeof value.pr_url === 'string' && normalizePrUrl(value.pr_url) === value.pr_url
    && text(value.owner, 100) && text(value.repository, 100)
    && count(value.pr_number) && value.pr_number > 0
    && value.pr_url === `https://github.com/${value.owner}/${value.repository}/pull/${value.pr_number}`
    && optionalText(value.title, 10_000) && oneOf(statuses, value.status)
    && count(value.files_seen) && count(value.files_reviewed) && count(value.files_skipped)
    && value.files_reviewed + value.files_skipped <= value.files_seen
    && count(value.findings_count)
    && optionalText(value.model, 100) && optionalText(value.error_code, 50)
    && timestamp(value.created_at)
    && (value.started_at === null || timestamp(value.started_at))
    && (value.completed_at === null || timestamp(value.completed_at));
}

function finding(value: unknown): value is ReviewFinding {
  return record(value) && typeof value.id === 'string' && UUID.test(value.id)
    && oneOf(severities, value.severity) && oneOf(categories, value.category)
    && oneOf(confidences, value.confidence) && text(value.file_path)
    && (value.line === null || (count(value.line) && value.line > 0))
    && text(value.title, 200) && text(value.explanation, 4000)
    && text(value.evidence, 4000) && text(value.suggestion, 4000);
}

function file(value: unknown): value is ReviewFile {
  return record(value) && text(value.path) && text(value.status, 20)
    && count(value.additions) && count(value.deletions) && typeof value.reviewed === 'boolean'
    && (value.skip_reason === null
      || (typeof value.skip_reason === 'string' && Object.hasOwn(skipReasons, value.skip_reason)))
    && !(value.reviewed && value.skip_reason !== null);
}

function detail(value: unknown, id: string): value is ReviewDetail {
  return record(value) && summary(value) && value.id === id && detailFields(value);
}

function detailFields(value: Record<string, unknown>): boolean {
  return optionalText(value.summary)
    && (value.base_sha === null || (typeof value.base_sha === 'string' && SHA.test(value.base_sha)))
    && (value.head_sha === null || (typeof value.head_sha === 'string' && SHA.test(value.head_sha)))
    && Array.isArray(value.files) && value.files.length <= 300 && value.files.every(file)
    && Array.isArray(value.findings) && value.findings.length <= 50 && value.findings.every(finding)
    && value.findings.length === value.findings_count;
}

function page(value: unknown): value is ReviewPage {
  return record(value) && count(value.total) && count(value.limit) && count(value.offset)
    && Array.isArray(value.items) && value.items.length <= value.limit && value.items.every(summary);
}

class ReviewClientError extends Error {}

function safeError(error: unknown, action: string): never {
  if (error instanceof ReviewClientError || axios.isCancel(error)) throw error;
  if (axios.isAxiosError(error)) {
    if (error.code === 'ETIMEDOUT' || error.code === 'ECONNABORTED') {
      throw new ReviewClientError(`${action} timed out. Please try again.`);
    }
    const data: unknown = error.response?.data;
    if (record(data) && record(data.detail) && typeof data.detail.code === 'string'
      && Object.hasOwn(messages, data.detail.code)) {
      throw new ReviewClientError(messages[data.detail.code]);
    }
    if (error.response) {
      throw new ReviewClientError(`${action} failed (HTTP ${error.response.status}). Please try again.`);
    }
    throw new ReviewClientError('Could not reach GitFox. Make sure the backend is running and try again.');
  }
  throw new ReviewClientError(`${action} failed. Please try again.`);
}

const unexpected = (action: string) => new ReviewClientError(`${action} returned an unexpected response.`);

export async function startReview(prUrl: string): Promise<string> {
  const action = 'Starting the review';
  try {
    const response = await apiClient.post<unknown>('/api/v1/reviews', { pr_url: prUrl });
    const data = response.data;
    if (!record(data) || typeof data.id !== 'string' || !UUID.test(data.id)
      || data.status !== 'pending' || data.pr_url !== prUrl) throw unexpected(action);
    return data.id;
  } catch (error) {
    safeError(error, action);
  }
}

export async function fetchReview(id: string, signal: AbortSignal): Promise<ReviewDetail> {
  const action = 'Loading the review';
  if (!UUID.test(id)) throw new ReviewClientError('This review link is not valid.');
  try {
    const response = await apiClient.get<unknown>(`/api/v1/reviews/${id}`, { signal });
    if (!detail(response.data, id)) throw unexpected(action);
    return response.data;
  } catch (error) {
    safeError(error, action);
  }
}

export async function fetchReviews(limit: number, offset: number, signal: AbortSignal): Promise<ReviewPage> {
  const action = 'Loading review history';
  try {
    const response = await apiClient.get<unknown>('/api/v1/reviews', { params: { limit, offset }, signal });
    if (!page(response.data)) throw unexpected(action);
    return response.data;
  } catch (error) {
    safeError(error, action);
  }
}

export function isReviewId(value: string): boolean {
  return UUID.test(value);
}

export function isActive(status: ReviewStatus): boolean {
  return status === 'pending' || status === 'running';
}
