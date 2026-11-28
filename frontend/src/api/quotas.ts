import apiClient from './client';

// ── Квоты фич ─────────────────────────────────────────────────────────

export interface FeatureQuota {
  id: number;
  feature: string;
  feature_label?: string;
  user_id: number | null;
  username?: string | null;
  limit_value: number | null;
  window_seconds: number;
  description: string | null;
  is_enabled: boolean;
  is_default: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface QuotaFeature {
  name: string;
  label: string;
}

export interface EffectiveQuota {
  feature: string;
  label: string;
  limit_value: number | null;
  window_seconds: number;
  source: 'database' | 'config';
}

export interface QuotasResponse {
  quotas: FeatureQuota[];
  features: QuotaFeature[];
  effective: EffectiveQuota[];
}

export interface QuotaUpdate {
  feature: string;
  limit_value: number | null;
  window_seconds?: number;
  user_id?: number | null;
  description?: string;
  is_enabled?: boolean;
}

export function getQuotas(): Promise<QuotasResponse> {
  return apiClient.get<QuotasResponse>('/api/admin/quotas').then((r) => r.data);
}

export function setQuota(payload: QuotaUpdate): Promise<{ quota: FeatureQuota }> {
  // Тело обязательно: без Content-Type application/json глобальный
  // middleware отвечает 415.
  return apiClient
    .put<{ quota: FeatureQuota }>('/api/admin/quotas', payload)
    .then((r) => r.data);
}

export function deleteQuota(quotaId: number): Promise<void> {
  return apiClient.delete(`/api/admin/quotas/${quotaId}`).then(() => undefined);
}

// ── Расход ────────────────────────────────────────────────────────────

export interface UsageBucket {
  user_id: number | null;
  username: string | null;
  total: number;
  allowed: number;
  denied: number;
  error: number;
}

export interface UsageSummary {
  feature: string | null;
  feature_label?: string | null;
  days: number;
  totals: { allowed: number; denied: number; error: number };
  by_user: UsageBucket[];
  by_day: Record<string, number>;
}

export function getUsage(days = 7, feature?: string): Promise<UsageSummary> {
  const params: Record<string, string | number> = { days };
  if (feature) params.feature = feature;
  return apiClient
    .get<UsageSummary>('/api/admin/usage', { params })
    .then((r) => r.data);
}

export interface UsageEvent {
  id: number;
  feature: string;
  user_id: number | null;
  username: string | null;
  action: string;
  outcome: 'allowed' | 'denied' | 'error';
  target_type: string | null;
  target_id: number | null;
  meta: Record<string, unknown>;
  created_at: string | null;
}

export function getUsageEvents(params: {
  feature?: string;
  user_id?: number;
  outcome?: string;
  limit?: number;
} = {}): Promise<{ events: UsageEvent[]; total: number }> {
  return apiClient
    .get<{ events: UsageEvent[]; total: number }>('/api/admin/usage/events', {
      params,
    })
    .then((r) => r.data);
}

// ── Лимит сессий ──────────────────────────────────────────────────────

export interface SessionQuota {
  max_sessions: number;
  active_count?: number;
  limit_reached?: boolean;
  sessions?: Array<Record<string, unknown>>;
  username?: string | null;
  note?: string;
}

export function getSessionQuota(userId?: number): Promise<SessionQuota> {
  return apiClient
    .get<SessionQuota>('/api/admin/sessions/quota', {
      params: userId ? { user_id: userId } : {},
    })
    .then((r) => r.data);
}

export function setSessionQuota(maxSessions: number): Promise<SessionQuota> {
  return apiClient
    .put<SessionQuota>('/api/admin/sessions/quota', {
      max_sessions: maxSessions,
    })
    .then((r) => r.data);
}
