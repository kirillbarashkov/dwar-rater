import apiClient from './client';

/** Одна ссылка «на основе чего» — правило игры или каталог. */
export interface AdvisorReference {
  id: number;
  collection: string;
  snippet: string;
  score: number;
  source_label: string | null;
  source_url: string | null;
}

export interface AdvisorQuota {
  allowed: boolean;
  limit: number | null;
  used: number | null;
  window_seconds: number | null;
  resets_at?: string | null;
  reason?: string;
  message?: string;
}

export interface AdvisorAnswer {
  run_id: number;
  skill: string;
  summary: string;
  steps: unknown[];
  phases: unknown[];
  power_gap: number;
  fallback: boolean;
  fallback_reason?: string | null;
  references: AdvisorReference[];
  rag_meta: {
    retrieved_count?: number;
    collections?: string[];
    retrieval_ms?: number;
    llm_ms?: number;
    error?: string;
  };
  quota: AdvisorQuota;
}

export interface AdvisorQuotaError extends Error {
  quota?: AdvisorQuota;
  status?: number;
}

/**
 * Запрос к советнику по треку.
 *
 * Отказ по квоте (429) и выключенная фича (503) различаются по коду ответа:
 * первый лечится ожиданием, второй — обращением к админу, и показывать их
 * одним текстом нельзя.
 */
export async function analyzeTrack(
  trackId: number,
  question?: string,
): Promise<AdvisorAnswer> {
  try {
    const response = await apiClient.post(`/api/tracks/${trackId}/ai-analyze`, {
      question: question || undefined,
    });
    return response.data as AdvisorAnswer;
  } catch (error: unknown) {
    const axiosError = error as {
      response?: { status?: number; data?: { error?: string; quota?: AdvisorQuota } };
    };
    const status = axiosError.response?.status;
    const data = axiosError.response?.data;
    const wrapped: AdvisorQuotaError = new Error(
      data?.error || 'Советник недоступен',
    );
    wrapped.status = status;
    wrapped.quota = data?.quota;
    throw wrapped;
  }
}
