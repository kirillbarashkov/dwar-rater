import { useState } from 'react';
import { analyzeTrack } from '../../api/advisor';
import type { AdvisorAnswer, AdvisorQuotaError } from '../../api/advisor';
import './AIAdvisorPanel.css';

interface AIAdvisorPanelProps {
  trackId: number;
}

const collectionLabels: Record<string, string> = {
  game_rule: 'правило игры',
  reference_build: 'эталонная сборка',
  dwar_catalog: 'каталог предметов',
  character_snapshot: 'снапшот персонажа',
  snapshot_equipment: 'экипировка',
  improvement_track: 'трек улучшений',
};

const plural = (n: number | null | undefined, one: string, few: string, many: string) => {
  if (n === null || n === undefined) return '';
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
};

/**
 * Панель советника: кнопка запроса, ответ и раздел «на основе чего».
 *
 * Секция «на основе чего» не украшение: советник может ответить без RAG
 * (база пуста или недоступна), и пользователь должен видеть, опирался ли
 * ответ на правила игры или модель отвечала «по памяти».
 */
export function AIAdvisorPanel({ trackId }: AIAdvisorPanelProps) {
  const [answer, setAnswer] = useState<AdvisorAnswer | null>(null);
  const [question, setQuestion] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [quotaMessage, setQuotaMessage] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [showRefs, setShowRefs] = useState(false);

  const ask = async () => {
    setLoading(true);
    setError(null);
    setQuotaMessage(null);
    try {
      const result = await analyzeTrack(trackId, question.trim() || undefined);
      setAnswer(result);
    } catch (err) {
      const quotaErr = err as AdvisorQuotaError;
      if (quotaErr.status === 429 || quotaErr.status === 503) {
        setQuotaMessage(quotaErr.message);
      } else {
        setError(quotaErr.message || 'Не удалось получить ответ');
      }
    } finally {
      setLoading(false);
    }
  };

  const refs = answer?.references ?? [];
  const meta = answer?.rag_meta ?? {};
  const quota = answer?.quota;

  return (
    <section className="advisor-panel">
      <header className="advisor-head">
        <h4 className="advisor-title">AI-советник</h4>
        {quota && typeof quota.used === 'number' && typeof quota.limit === 'number' && (
          <span className="advisor-quota" title="Расход за сутки">
            {quota.used} из {quota.limit} {plural(quota.limit, 'запроса', 'запросов', 'запросов')}
          </span>
        )}
      </header>

      <div className="advisor-controls">
        <input
          className="advisor-input"
          type="text"
          placeholder="Что спросить? Например: что даст больший прирост за неделю"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !loading) ask();
          }}
          disabled={loading}
        />
        <button className="btn btn-primary btn-sm" onClick={ask} disabled={loading}>
          {loading ? '⏳ Думаю…' : '✦ Спросить советника'}
        </button>
      </div>

      {quotaMessage && (
        <div className="advisor-banner advisor-banner--quota">{quotaMessage}</div>
      )}
      {error && <div className="advisor-banner advisor-banner--error">{error}</div>}

      {answer && (
        <div className="advisor-answer">
          {answer.fallback && (
            <div className="advisor-banner advisor-banner--fallback">
              Модель недоступна — показан детерминированный расчёт.
              {answer.fallback_reason ? ` (${answer.fallback_reason})` : ''}
            </div>
          )}

          <p className="advisor-summary">{answer.summary}</p>

          <div className="advisor-metrics">
            <span>разрыв: {answer.power_gap}</span>
            <span>
              контекст: {meta.retrieved_count ?? 0}{' '}
              {plural(meta.retrieved_count ?? 0, 'документ', 'документа', 'документов')}
            </span>
            {typeof meta.llm_ms === 'number' && <span>модель: {meta.llm_ms} мс</span>}
          </div>

          <button
            className="advisor-refs-toggle"
            onClick={() => setShowRefs((v) => !v)}
            aria-expanded={showRefs}
          >
            {showRefs ? '▾' : '▸'} на основе чего ({refs.length})
          </button>

          {showRefs && (
            <div className="advisor-refs">
              {refs.length === 0 && (
                <p className="advisor-refs-empty">
                  Ответ получен без базы знаний: правила игры не найдены или поиск
                  недоступен. Такой ответ стоит проверять по справочнику.
                </p>
              )}
              {refs.map((ref) => (
                <article key={`${ref.collection}-${ref.id}`} className="advisor-ref">
                  <div className="advisor-ref-head">
                    <span className="advisor-ref-kind">
                      {collectionLabels[ref.collection] ?? ref.collection}
                    </span>
                    <span className="advisor-ref-score">{ref.score}</span>
                  </div>
                  <p className="advisor-ref-snippet">{ref.snippet}</p>
                  {ref.source_url && (
                    <a
                      className="advisor-ref-link"
                      href={ref.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      источник
                    </a>
                  )}
                </article>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export default AIAdvisorPanel;
