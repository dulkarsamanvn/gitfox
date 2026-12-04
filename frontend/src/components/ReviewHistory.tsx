import { useState } from 'react';
import { HISTORY_PAGE_SIZE, useReviewHistory } from '../hooks/useReviews';
import { formatTime } from './ReviewReport';

const statusLabels = { pending: 'Queued', running: 'Running', completed: 'Completed', failed: 'Failed' } as const;

export function ReviewHistory({ selectedId, onSelect }: {
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const [offset, setOffset] = useState(0);
  const history = useReviewHistory(offset);
  const data = history.data;

  return (
    <section className="review-history" aria-labelledby="review-history-title">
      <div className="page-heading">
        <div>
          <p className="eyebrow">HISTORY</p>
          <h2 className="page-label" id="review-history-title">Recent reviews</h2>
        </div>
        <button className="refresh-button" type="button" onClick={() => void history.refetch()} disabled={history.isFetching}>
          {history.isFetching ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>

      {history.isPending && <p className="review-notice" role="status">Loading review history…</p>}
      {history.error && <p className="preview-error" role="alert">{history.error.message}</p>}
      {data && data.total === 0 && (
        <div className="preview-empty">No reviews yet. Preview a pull request above, then run an AI review.</div>
      )}
      {data && data.items.length > 0 && (
        <ul className="history-list">
          {data.items.map(item => (
            <li key={item.id}>
              <button
                type="button" className="history-item" onClick={() => onSelect(item.id)}
                aria-current={item.id === selectedId ? 'true' : undefined}
              >
                <span className="history-main">
                  <span className="history-title">{item.title ?? `Pull request #${item.pr_number}`}</span>
                  <span className="history-repo">{item.owner}/{item.repository} #{item.pr_number}</span>
                </span>
                <span className="history-meta">
                  <span className={`review-status review-status--${item.status}`}>{statusLabels[item.status]}</span>
                  <span>
                    {item.status === 'completed'
                      ? `${item.findings_count} finding${item.findings_count === 1 ? '' : 's'}`
                      : formatTime(item.created_at)}
                  </span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {data && data.total > HISTORY_PAGE_SIZE && (
        <nav className="history-pages" aria-label="Review history pages">
          <button type="button" className="preview-cancel" disabled={offset === 0}
            onClick={() => setOffset(Math.max(0, offset - HISTORY_PAGE_SIZE))}>Newer</button>
          <span>{offset + 1}–{Math.min(offset + HISTORY_PAGE_SIZE, data.total)} of {data.total}</span>
          <button type="button" className="preview-cancel" disabled={offset + HISTORY_PAGE_SIZE >= data.total}
            onClick={() => setOffset(offset + HISTORY_PAGE_SIZE)}>Older</button>
        </nav>
      )}
    </section>
  );
}
