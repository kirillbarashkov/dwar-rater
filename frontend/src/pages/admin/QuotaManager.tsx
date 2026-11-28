import { useState, useEffect, useCallback } from 'react';
import { usePermission } from '../../hooks/useAuth';
import {
  getQuotas,
  setQuota,
  deleteQuota,
  getUsage,
  getUsageEvents,
  getSessionQuota,
  setSessionQuota,
  type FeatureQuota,
  type EffectiveQuota,
  type UsageSummary,
  type UsageEvent,
} from '../../api/quotas';
import { showToast } from '../../components/ui/Toast';
import './QuotaManager.css';

const FEATURE_ID = 'ai_advisor';

function windowLabel(seconds: number): string {
  if (seconds % 86400 === 0) {
    const days = seconds / 86400;
    return days === 1 ? 'в сутки' : `за ${days} суток`;
  }
  if (seconds % 3600 === 0) {
    const hours = seconds / 3600;
    return hours === 1 ? 'в час' : `за ${hours} часов`;
  }
  return `за ${seconds} с`;
}

function limitText(quota: FeatureQuota): string {
  if (!quota.is_enabled) return 'выключено';
  if (quota.limit_value === null) return 'без ограничений';
  if (quota.limit_value === 0) return 'закрыто';
  return `${quota.limit_value} ${windowLabel(quota.window_seconds)}`;
}

function formatDate(value: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString('ru-RU');
}

export function QuotaManager() {
  const [quotas, setQuotas] = useState<FeatureQuota[]>([]);
  const [effectiveQuotas, setEffectiveQuotas] = useState<EffectiveQuota[]>([]);
  const [usage, setUsage] = useState<UsageSummary | null>(null);
  const [events, setEvents] = useState<UsageEvent[]>([]);
  const [maxSessions, setMaxSessions] = useState(1);
  const [sessionsNote, setSessionsNote] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  // Изменение лимитов требует admin:write. При admin:read вкладка
  // открывается (посмотреть расход), но кнопки правки недоступны —
  // иначе админ увидел бы активную кнопку и получил бы 403 от бэкенда.
  const canEdit = usePermission('admin', 'write') === 'full';

  // Форма редактирования общего лимита фичи.
  const [limitValue, setLimitValue] = useState('2');
  const [windowSeconds, setWindowSeconds] = useState('86400');
  const [description, setDescription] = useState('');

  const load = useCallback(async () => {
    try {
      const [quotasRes, usageRes, eventsRes, sessionsRes] = await Promise.all([
        getQuotas(),
        getUsage(7),
        getUsageEvents({ limit: 50 }),
        getSessionQuota(),
      ]);
      setQuotas(quotasRes.quotas);
      setEffectiveQuotas(quotasRes.effective ?? []);
      setUsage(usageRes);
      setEvents(eventsRes.events);
      setMaxSessions(sessionsRes.max_sessions);
      setSessionsNote(sessionsRes.note ?? '');

      // Подставляем текущие значения общего лимита в форму.
      // Берём ЭФФЕКТИВНОЕ значение (то, что действует сейчас): пока
      // строки в БД нет, действует дефолт из конфигурации, и пустое
      // поле выглядело бы как «лимита нет вовсе».
      const effective = quotasRes.effective?.find(
        (e) => e.feature === FEATURE_ID
      );
      if (effective) {
        setLimitValue(
          effective.limit_value === null ? '' : String(effective.limit_value)
        );
        setWindowSeconds(String(effective.window_seconds));
      } else {
        const general = quotasRes.quotas.find(
          (q) => q.feature === FEATURE_ID && q.user_id === null
        );
        if (general) {
          setLimitValue(
            general.limit_value === null ? '' : String(general.limit_value)
          );
          setWindowSeconds(String(general.window_seconds));
          setDescription(general.description ?? '');
        }
      }
    } catch (e: unknown) {
      setError(
        (e as { response?: { data?: { error?: string } } })?.response?.data
          ?.error || 'Не удалось загрузить данные квот'
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const handleSave = async () => {
    setSaving(true);
    setError('');
    try {
      // Пустая строка = «без ограничений» (null), а не 0.
      const parsedLimit = limitValue.trim() === '' ? null : Number(limitValue);
      if (parsedLimit !== null && (!Number.isFinite(parsedLimit) || parsedLimit < 0)) {
        setError('Лимит должен быть целым неотрицательным числом');
        setSaving(false);
        return;
      }
      await setQuota({
        feature: FEATURE_ID,
        limit_value: parsedLimit,
        window_seconds: Number(windowSeconds) || 86400,
        description: description || undefined,
      });
      showToast('Лимит сохранён', 'success');
      load();
    } catch (e: unknown) {
      setError(
        (e as { response?: { data?: { error?: string } } })?.response?.data
          ?.error || 'Ошибка сохранения лимита'
      );
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (quotaId: number) => {
    setError('');
    try {
      await deleteQuota(quotaId);
      showToast('Лимит снят', 'success');
      load();
    } catch (e: unknown) {
      setError(
        (e as { response?: { data?: { error?: string } } })?.response?.data
          ?.error || 'Ошибка удаления лимита'
      );
    }
  };

  const handleSaveSessions = async () => {
    setError('');
    try {
      const res = await setSessionQuota(Number(maxSessions));
      setMaxSessions(res.max_sessions);
      if (res.note) setSessionsNote(res.note);
      showToast('Лимит сессий обновлён', 'success');
    } catch (e: unknown) {
      setError(
        (e as { response?: { data?: { error?: string } } })?.response?.data
          ?.error || 'Ошибка сохранения лимита сессий'
      );
    }
  };

  if (loading) {
    return <div className="quota-loading">Загрузка…</div>;
  }

  const totals = usage?.totals;
  const generalQuota = quotas.find(
    (q) => q.feature === FEATURE_ID && q.user_id === null
  );
  const effective = effectiveQuotas?.find((e) => e.feature === FEATURE_ID);
  const personalQuotas = quotas.filter(
    (q) => q.feature === FEATURE_ID && q.user_id !== null
  );

  return (
    <div className="quota-manager">
      {error && <div className="quota-error">{error}</div>}

      <section className="quota-section">
        <h3 className="quota-section-title">Лимит фичи «AI-советник»</h3>
        <p className="quota-hint">
          Лимит считается по попыткам: неудачный вызов модели тоже израсходует
          квоту. Окно скользящее — «2 запроса в сутки» значит «не чаще 2 раз
          за любые сутки».
        </p>

        <div className="quota-form">
          <label className="quota-field">
            <span>Лимит</span>
            <input
              type="number"
              min="0"
              value={limitValue}
              placeholder="пусто = без ограничений"
              onChange={(e) => setLimitValue(e.target.value)}
            />
          </label>
          <label className="quota-field">
            <span>Окно (сек)</span>
            <input
              type="number"
              min="1"
              value={windowSeconds}
              onChange={(e) => setWindowSeconds(e.target.value)}
            />
          </label>
          <label className="quota-field quota-field-wide">
            <span>Описание</span>
            <input
              type="text"
              value={description}
              placeholder="например: 2 запроса в сутки"
              onChange={(e) => setDescription(e.target.value)}
            />
          </label>
          <button
            className="btn btn-primary"
            onClick={handleSave}
            disabled={saving || !canEdit}
            title={canEdit ? undefined : 'Нужно право «Управление пользователями и ролями»'}
          >
            {saving ? 'Сохранение…' : 'Сохранить лимит'}
          </button>
        </div>

        {!canEdit && (
          <p className="quota-readonly-note">
            Просмотр доступен, изменение лимитов — нет: нужна роль с правом
            «Управление пользователями и ролями» (admin:write).
          </p>
        )}

        <div className="quota-current">
          Текущий общий лимит:{' '}
          <strong>
            {effective
              ? effective.limit_value === null
                ? 'без ограничений'
                : `${effective.limit_value} ${windowLabel(effective.window_seconds)}`
              : generalQuota
                ? limitText(generalQuota)
                : 'не задан'}
          </strong>
          {effective && effective.source === 'config' && (
            <span className="quota-current-note">
              {' '}
              (дефолт из конфигурации — задайте свой, чтобы он действовал
              независимо от настроек сервера)
            </span>
          )}
          {effective && effective.limit_value !== null && effective.limit_value >= 0 && (
            <span className="quota-current-note">
              {' '}
              (0 — фича закрыта, пусто — без ограничений)
            </span>
          )}
        </div>

        {personalQuotas.length > 0 && (
          <table className="quota-table">
            <thead>
              <tr>
                <th>Пользователь</th>
                <th>Лимит</th>
                <th>Описание</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {personalQuotas.map((q) => (
                <tr key={q.id}>
                  <td>{q.username || `#${q.user_id}`}</td>
                  <td>{limitText(q)}</td>
                  <td>{q.description || '—'}</td>
                  <td>
                    <button
                      className="btn btn-ghost btn-sm"
                      onClick={() => handleDelete(q.id)}
                      disabled={!canEdit}
                    >
                      Снять
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section className="quota-section">
        <h3 className="quota-section-title">Расход за 7 дней</h3>
        <div className="quota-totals">
          <div className="quota-total">
            <span className="quota-total-value">{totals?.allowed ?? 0}</span>
            <span className="quota-total-label">использовано</span>
          </div>
          <div className="quota-total">
            <span className="quota-total-value">{totals?.denied ?? 0}</span>
            <span className="quota-total-label">отказов по лимиту</span>
          </div>
          <div className="quota-total">
            <span className="quota-total-value">{totals?.error ?? 0}</span>
            <span className="quota-total-label">ошибок</span>
          </div>
        </div>

        {usage && usage.by_user.length > 0 && (
          <table className="quota-table">
            <thead>
              <tr>
                <th>Пользователь</th>
                <th>Всего</th>
                <th>Использовано</th>
                <th>Отказов</th>
                <th>Ошибок</th>
              </tr>
            </thead>
            <tbody>
              {usage.by_user.map((row) => (
                <tr key={row.user_id ?? 'anon'}>
                  <td>{row.username || '(аноним)'}</td>
                  <td>{row.total}</td>
                  <td>{row.allowed}</td>
                  <td>{row.denied}</td>
                  <td>{row.error}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {events.length > 0 && (
          <details className="quota-events">
            <summary>Журнал попыток (последние {events.length})</summary>
            <table className="quota-table">
              <thead>
                <tr>
                  <th>Когда</th>
                  <th>Пользователь</th>
                  <th>Исход</th>
                </tr>
              </thead>
              <tbody>
                {events.map((event) => (
                  <tr key={event.id}>
                    <td>{formatDate(event.created_at)}</td>
                    <td>{event.username || '(аноним)'}</td>
                    <td>
                      <span
                        className={`quota-outcome quota-outcome-${event.outcome}`}
                      >
                        {event.outcome === 'allowed'
                          ? 'использовано'
                          : event.outcome === 'denied'
                            ? 'отказ'
                            : 'ошибка'}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </details>
        )}
      </section>

      <section className="quota-section">
        <h3 className="quota-section-title">Одновременные сессии</h3>
        <p className="quota-hint">
          {sessionsNote ||
            'При превышении лимита вытесняется самая старая активная сессия.'}
        </p>
        <div className="quota-form">
          <label className="quota-field">
            <span>Сессий на пользователя</span>
            <input
              type="number"
              min="0"
              value={maxSessions}
              onChange={(e) => setMaxSessions(Number(e.target.value))}
            />
          </label>
          <button className="btn btn-primary" onClick={handleSaveSessions} disabled={!canEdit}>
            Сохранить
          </button>
        </div>
      </section>
    </div>
  );
}
