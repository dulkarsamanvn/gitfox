import { useState } from 'react';
import { skipReasons } from '../api/pullRequests';
import { failureMessage, isActive, severities } from '../api/reviews';
import type { ReviewDetail, ReviewFinding, Severity } from '../api/reviews';
import { useReview } from '../hooks/useReviews';

const severityLabels: Record<Severity, string> = {
  critical: 'Critical', high: 'High', medium: 'Medium', low: 'Low', info: 'Info',
};
const statusLabels = { pending: 'Queued', running: 'Running', completed: 'Completed', failed: 'Failed' } as const;

export function formatTime(value: string | null): string {
  return value ? new Date(value).toLocaleString() : '—';
}

function sourceLink(review: ReviewDetail, finding: ReviewFinding): string | null {
  if (!review.head_sha) return null;
  const path = finding.file_path.split('/').map(encodeURIComponent).join('/');
  const anchor = finding.line ? `#L${finding.line}` : '';
  return `https://github.com/${review.owner}/${review.repository}/blob/${review.head_sha}/${path}${anchor}`;
}

function FindingCard({ review, finding }: { review: ReviewDetail; finding: ReviewFinding }) {
  const link = sourceLink(review, finding);
  const location = `${finding.file_path}${finding.line ? `:${finding.line}` : ''}`;
  return (
    <article className={`finding finding--${finding.severity}`} aria-labelledby={`finding-${finding.id}`}>
      <header className="finding-header">
        <span className={`severity severity--${finding.severity}`}>{severityLabels[finding.severity]}</span>
        <h4 id={`finding-${finding.id}`}>{finding.title}</h4>
      </header>
      <p className="finding-meta">
        {link
          ? <a href={link} target="_blank" rel="noreferrer"><code>{location}</code></a>
          : <code>{location}</code>}
        <span>{finding.category}</span>
        <span>{finding.confidence} confidence</span>
      </p>
      <p className="finding-explanation">{finding.explanation}</p>
      <div className="finding-block">
        <h5>Evidence</h5>
        <pre tabIndex={0} aria-label={`Evidence for ${finding.title}`}><code>{finding.evidence}</code></pre>
      </div>
      <div className="finding-block">
        <h5>Suggested fix</h5>
        <p>{finding.suggestion}</p>
      </div>
    </article>
  );
}

function Findings({ review }: { review: ReviewDetail }) {
  const [filter, setFilter] = useState<Severity | 'all'>('all');
  const counts = Object.fromEntries(severities.map(s => [s, 0])) as Record<Severity, number>;
  for (const finding of review.findings) counts[finding.severity]++;
  const shown = filter === 'all' ? review.findings : review.findings.filter(f => f.severity === filter);

  if (review.files_reviewed === 0) {
    return <p className="review-notice">No files were sent for AI review. Check the skipped-file reasons below.</p>;
  }
  if (review.findings.length === 0) {
    return <p className="review-notice">No grounded issues were found in the reviewed files.</p>;
  }
  return (
    <>
      <div className="severity-filter" role="group" aria-label="Filter findings by severity">
        <button type="button" aria-pressed={filter === 'all'} onClick={() => setFilter('all')}>
          All <span>{review.findings.length}</span>
        </button>
        {severities.map(severity => (
          <button
            key={severity} type="button" aria-pressed={filter === severity}
            disabled={counts[severity] === 0} onClick={() => setFilter(severity)}
            className={`severity-filter--${severity}`}
          >
            {severityLabels[severity]} <span>{counts[severity]}</span>
          </button>
        ))}
      </div>
      <p className="visually-hidden" role="status">
        Showing {shown.length} of {review.findings.length} findings.
      </p>
      <div className="finding-list">
        {shown.map(finding => <FindingCard key={finding.id} review={review} finding={finding} />)}
      </div>
    </>
  );
}

function Coverage({ review }: { review: ReviewDetail }) {
  if (review.files.length === 0) return null;
  return (
    <details className="review-files">
      <summary>Files ({review.files.length})</summary>
      <ul>
        {review.files.map(file => (
          <li key={file.path}>
            <code>{file.path}</code>
            <span className={file.reviewed ? 'file-reviewed' : 'file-skipped'}>
              {file.reviewed ? 'Reviewed' : file.skip_reason ? skipReasons[file.skip_reason] : 'Not reviewed'}
            </span>
          </li>
        ))}
      </ul>
    </details>
  );
}

function ReviewBody({ review }: { review: ReviewDetail }) {
  if (isActive(review.status)) {
    return (
      <div className="preview-progress" role="status">
        <span className="preview-spinner" aria-hidden="true" />
        <div>
          <p>{review.status === 'pending' ? 'Review queued…' : 'Reviewing the selected changes…'}</p>
          <span>This page updates automatically. Reviews can take a few minutes.</span>
        </div>
      </div>
    );
  }
  if (review.status === 'failed') {
    return (
      <div className="review-failed" role="alert">
        <p>{failureMessage(review.error_code)}</p>
        {review.error_code && <code>{review.error_code}</code>}
      </div>
    );
  }
  return (
    <>
      <p className="review-caution">
        AI findings can be wrong or incomplete. Verify each one before acting on it.
      </p>
      {review.summary && <p className="review-summary">{review.summary}</p>}
      <dl className="preview-totals">
        <div><dt>Changed files</dt><dd>{review.files_seen}</dd></div>
        <div><dt>Reviewed</dt><dd>{review.files_reviewed}</dd></div>
        <div><dt>Skipped</dt><dd>{review.files_skipped}</dd></div>
        <div><dt>Findings</dt><dd>{review.findings_count}</dd></div>
      </dl>
      <Findings review={review} />
      <Coverage review={review} />
    </>
  );
}

export function ReviewReport({ id, onClose }: { id: string; onClose: () => void }) {
  const query = useReview(id);
  const review = query.data;

  return (
    <section className="review-report" aria-labelledby="review-report-title" aria-busy={query.isPending}>
      <div className="review-report-top">
        <p className="eyebrow">AI REVIEW</p>
        <button type="button" className="preview-cancel" onClick={onClose}>Close report</button>
      </div>
      {query.isPending && <p className="review-notice" role="status">Loading review…</p>}
      {query.error && !review && (
        <div className="review-failed" role="alert">
          <p>{query.error.message}</p>
          <button type="button" className="preview-cancel" onClick={() => void query.refetch()}>Try again</button>
        </div>
      )}
      {query.error && review && (
        <p className="preview-error" role="alert">
          Could not refresh this review: {query.error.message}
        </p>
      )}
      {review && (
        <>
          <div className="preview-result-heading">
            <div>
              <p className="preview-repository">{review.owner}/{review.repository} <span>#{review.pr_number}</span></p>
              <h2 id="review-report-title">{review.title ?? `Pull request #${review.pr_number}`}</h2>
              <p className="preview-author">
                Requested {formatTime(review.created_at)}
                {review.model && <> · <code>{review.model}</code></>}
              </p>
            </div>
            <div className="preview-result-links">
              <span className={`review-status review-status--${review.status}`}>{statusLabels[review.status]}</span>
              <a href={review.pr_url} target="_blank" rel="noreferrer">View on GitHub</a>
            </div>
          </div>
          <ReviewBody review={review} />
        </>
      )}
      {!review && !query.isPending && <h2 id="review-report-title" className="visually-hidden">Review</h2>}
    </section>
  );
}
