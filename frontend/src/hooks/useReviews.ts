import { useEffect } from 'react';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { fetchReview, fetchReviews, isActive, startReview } from '../api/reviews';

const POLL_MS = 2_000;
export const HISTORY_PAGE_SIZE = 10;

export function useStartReview(onStarted: (id: string) => void) {
  const queryClient = useQueryClient();
  const mutation = useMutation({
    mutationFn: startReview,
    retry: false,
    networkMode: 'always',
    onSuccess: id => {
      void queryClient.invalidateQueries({ queryKey: ['reviews'] });
      onStarted(id);
    },
  });
  return {
    start: (prUrl: string) => { if (!mutation.isPending) mutation.mutate(prUrl); },
    pending: mutation.isPending,
    error: mutation.error?.message,
    reset: mutation.reset,
  };
}

export function useReview(id: string | null) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ['review', id],
    queryFn: ({ signal }) => fetchReview(id!, signal),
    enabled: id !== null,
    retry: false,
    networkMode: 'always',
    refetchInterval: current => {
      const data = current.state.data;
      return data && isActive(data.status) && !current.state.error ? POLL_MS : false;
    },
  });
  const status = query.data?.status;

  // Refresh history when a review reaches a final status.
  useEffect(() => {
    if (status === 'completed' || status === 'failed') {
      void queryClient.invalidateQueries({ queryKey: ['reviews'] });
    }
  }, [status, queryClient]);

  return query;
}

export function useReviewHistory(offset: number) {
  return useQuery({
    queryKey: ['reviews', offset],
    queryFn: ({ signal }) => fetchReviews(HISTORY_PAGE_SIZE, offset, signal),
    retry: false,
    networkMode: 'always',
    placeholderData: keepPreviousData,
    refetchInterval: current =>
      current.state.data?.items.some(item => isActive(item.status)) ? POLL_MS * 2 : false,
  });
}
