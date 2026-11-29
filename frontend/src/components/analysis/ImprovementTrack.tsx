import { toPayload } from '../../utils/payload';
import { useState, useEffect, useMemo, useRef } from 'react';
import type { ImprovementStep, TrackPhase, TargetType, CharacterSummary } from '../../types/track';
import { generateTrack, updateStep, reEvaluateTrack } from '../../api/tracks';
import { getCompareCharacters } from '../../api/compare';
import { getSnapshots, getSnapshot } from '../../api/snapshots';
import { analyzeCharacter } from '../../api/analyze';
import type { AnalysisResult } from '../../types/character';
import type { ScenarioSummary } from '../../types/scenario';
import type { Snapshot } from '../../types/snapshot';
import { getScenarios } from '../../api/scenarios';
import { AIAdvisorPanel } from './AIAdvisorPanel';
import './ImprovementTrack.css';

interface ImprovementTrackPanelProps {
  character?: AnalysisResult | null;
}

const effortLabels: Record<string, string> = {
  low: 'низкие',
  medium: 'средние',
  high: 'высокие',
};

const phaseIcons: Record<string, string> = {
  level: '🛡',
  reputation: '🏅',
  equipment: '⚔️',
  stats: '📈',
  medals: '🎖',
};

const dwarProfileUrl = (nick?: string | null): string =>
  nick ? `https://w1.dwar.ru/user_info.php?nick=${encodeURIComponent(nick)}` : '';

function dwarProfileLink(nick?: string | null) {
  if (!nick) return null;
  return (
    <a className="it-hero-link" href={dwarProfileUrl(nick)} target="_blank" rel="noopener noreferrer">
      {nick}
    </a>
  );
}

function StepItem({ step, onToggle }: { step: ImprovementStep; onToggle: (id: string) => void }) {
  const priorityColors: Record<string, string> = {
    high: 'var(--red)',
    medium: 'var(--gold)',
    low: 'var(--text-muted)',
  };

  const typeLabels: Record<string, string> = {
    stat: 'Стат',
    hp: 'HP',
    equipment: 'Экипировка',
    medal: 'Медаль',
    effect: 'Эффект',
    level: 'Уровень',
  };

  const hasBreakdown = step.type === 'stat' || step.type === 'hp' || step.type === 'level';

  return (
    <div className={`track-step ${step.completed ? 'step-completed' : ''}`}>
      <input
        type="checkbox"
        checked={step.completed}
        onChange={() => onToggle(step.id)}
        className="step-checkbox"
        title={step.completed_auto ? 'Авто-отмечено по анализу' : undefined}
      />
      <div className="step-content">
        <div className="step-header">
          <span className="step-priority" style={{ backgroundColor: priorityColors[step.priority] }}>
            {step.priority}
          </span>
          <span className="step-type">{typeLabels[step.type] || step.type}</span>
          <span className={`step-title ${step.completed ? 'step-title-done' : ''}`}>{step.title}</span>
          <span className={`step-badge effort-${step.effort}`}>⚡ {effortLabels[step.effort] || step.effort}</span>
          <span className="step-badge roi">ROI {step.roi}</span>
        </div>
        <p className="step-desc">{step.description}</p>
        {hasBreakdown && (
          <div className="step-breakdown">
            <code>
              {step.current ?? '—'} → {typeof step.target === 'number' ? step.target : '—'} (Δ=+
              {step.delta}, {step.pct}%)
            </code>
          </div>
        )}
      </div>
    </div>
  );
}

function SummaryCard({ title, summary }: { title: string; summary: CharacterSummary }) {
  return (
    <div className="it-summary-card">
      <span className="it-summary-title">{title}</span>
      <span className="it-summary-name">{summary?.name || '—'}</span>
      <span className="it-summary-level">Уровень: {summary?.level || '—'}</span>
      <span className="it-summary-hp">HP: {summary?.hp || '—'}</span>
      {summary?.main_stats &&
        Object.entries(summary.main_stats)
          .slice(0, 3)
          .map(([stat, value]) => (
            <span key={stat} className="it-summary-stat">
              {stat}: {value}
            </span>
          ))}
    </div>
  );
}

function DiffView({ steps, source, target }: {
  steps: ImprovementStep[];
  source: CharacterSummary;
  target: CharacterSummary;
}) {
  const rows = useMemo(() => {
    return steps
      .filter((s) => s.type === 'stat' || s.type === 'hp' || s.type === 'level')
      .slice(0, 12)
      .map((s) => ({
        id: s.id,
        title: s.title,
        current: s.current,
        target: typeof s.target === 'number' ? s.target : '—',
        delta: s.delta,
        pct: s.pct,
      }));
  }, [steps]);

  return (
    <div className="it-diff">
      <div className="it-diff-header">
        <span className="it-diff-col">{source?.name || 'source'}</span>
        <span className="it-diff-col">{target?.name || 'target'}</span>
      </div>
      <table className="it-diff-table">
        <thead>
          <tr>
            <th>Параметр</th>
            <th>Source</th>
            <th>Target</th>
            <th>Δ</th>
            <th>%</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id}>
              <td>{r.title}</td>
              <td>{r.current ?? '—'}</td>
              <td>{r.target}</td>
              <td>+{r.delta}</td>
              <td>{r.pct}%</td>
            </tr>
          ))}
        </tbody>
      </table>
      {steps.some((s) => s.type === 'medal') && (
        <div className="it-diff-medals">
          <span className="it-diff-title">Недостающие медали:</span>
          {steps
            .filter((s) => s.type === 'medal')
            .map((s) => (
              <span key={s.id} className="it-diff-medal">
                🎖 {typeof s.target === 'string' ? s.target : s.title}
              </span>
            ))}
        </div>
      )}
    </div>
  );
}

export function ImprovementTrackPanel({ character }: ImprovementTrackPanelProps) {
  const [targetType, setTargetType] = useState<TargetType>('character');
  const [scenarios, setScenarios] = useState<ScenarioSummary[]>([]);
  const [snapshots, setSnapshots] = useState<{ id: number; name: string; added_at: string }[]>([]);
  const [selectedScenario, setSelectedScenario] = useState<number | null>(null);
  const [selectedSnapshot, setSelectedSnapshot] = useState<number | null>(null);
  const [targetUrl, setTargetUrl] = useState('');
  const [forceRefresh, setForceRefresh] = useState(false);

  // Scenario analysis is temporarily unavailable in the backend
  const scenarioAvailable = false;

  // Source selection: current analysis / saved snapshot / live URL
  const [sourceMode, setSourceMode] = useState<'current' | 'snapshot' | 'url'>('url');
  const [sourceSnapshots, setSourceSnapshots] = useState<Snapshot[]>([]);
  const [sourceSnapshotId, setSourceSnapshotId] = useState('');
  const [sourceUrl, setSourceUrl] = useState('');

  const [track, setTrack] = useState<{
    id: number;
    steps: ImprovementStep[];
    phases: TrackPhase[];
    total_progress: number;
    power_gap: number;
    source_summary: CharacterSummary;
    target_summary: CharacterSummary;
  } | null>(null);
  const [collapsedPhases, setCollapsedPhases] = useState<Record<string, boolean>>({});
  const [showDiff, setShowDiff] = useState(false);
  const [resyncNotice, setResyncNotice] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const lastSourceRef = useRef<Record<string, unknown> | null>(null);
  const [showNewTrackConfirm, setShowNewTrackConfirm] = useState(false);

  const loadTargets = async () => {
    try {
      const [sc, sn, snaps] = await Promise.all([
        getScenarios(),
        getCompareCharacters(),
        getSnapshots({ page: 1, per_page: 100 }),
      ]);
      setScenarios(sc);
      setSnapshots(sn.map((s) => ({ id: s.id, name: s.name, added_at: s.added_at })));
      setSourceSnapshots(snaps.snapshots);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    loadTargets();
  }, []);

  /** Resolve the source character dict according to sourceMode. */
  const resolveSource = async (): Promise<Record<string, unknown> | null> => {
    if (sourceMode === 'current') {
      return character ? toPayload(character) : null;
    }
    if (sourceMode === 'snapshot') {
      if (!sourceSnapshotId) return null;
      try {
        const snap = await getSnapshot(Number(sourceSnapshotId));
        return toPayload(snap);
      } catch {
        return null;
      }
    }
    // url mode
    if (!sourceUrl.trim()) return null;
    try {
      const analyzed = await analyzeCharacter(sourceUrl.trim(), forceRefresh);
      return toPayload(analyzed);
    } catch {
      return null;
    }
  };

  const sourceReady =
    sourceMode === 'current'
      ? !!character
      : sourceMode === 'snapshot'
        ? !!sourceSnapshotId
        : !!sourceUrl.trim();

  const handleGenerate = async () => {
    const targetRef =
      targetType === 'scenario'
        ? selectedScenario !== null
          ? String(selectedScenario)
          : ''
        : targetType === 'snapshot'
          ? selectedSnapshot !== null
            ? String(selectedSnapshot)
            : ''
          : targetUrl.trim();
    if (!targetRef) return;

    const source = await resolveSource();
    if (!source) return;
    lastSourceRef.current = source;

    setIsLoading(true);
    setResyncNotice(null);
    try {
      const result = await generateTrack({
        source,
        target_type: targetType,
        target_ref: targetRef,
        force_refresh: forceRefresh,
      });
      setTrack(result);
      setCollapsedPhases({});
    } catch {
      // ignore
    } finally {
      setIsLoading(false);
    }
  };

  const handleToggle = async (stepId: string) => {
    if (!track) return;
    const step = track.steps.find((s) => s.id === stepId);
    if (!step) return;
    try {
      const result = await updateStep(track.id, stepId, !step.completed);
      setTrack({ ...track, steps: result.steps, total_progress: result.total_progress });
    } catch {
      // ignore
    }
  };

  const handleReEvaluate = async () => {
    if (!track) return;
    setIsLoading(true);
    setResyncNotice(null);
    const source = (await resolveSource()) ?? lastSourceRef.current;
    if (!source) {
      setIsLoading(false);
      setResyncNotice('Не выбран источник — выберите персонажа/снапшот/ссылку или создайте трек заново');
      return;
    }
    try {
      const before = track.steps.filter((s) => s.completed).map((s) => s.id);
      const result = await reEvaluateTrack(
        track.id,
        source,
      );
      const after = result.steps.filter((s) => s.completed).map((s) => s.id);
      const autoDone = after.filter((id) => !before.includes(id)).length;
      const autoUndone = before.filter((id) => !after.includes(id)).length;
      const parts: string[] = [];
      if (autoDone) parts.push(`Авто-отмечено: ${autoDone}`);
      if (autoUndone) parts.push(`Снято: ${autoUndone}`);
      setResyncNotice(parts.length ? parts.join(' · ') : 'Изменений нет — цель достигнута по всем фактам');
      setTrack({
        ...track,
        steps: result.steps,
        phases: result.phases,
        total_progress: result.total_progress,
        power_gap: result.power_gap,
      });
    } catch {
      setResyncNotice('Не удалось пересчитать');
    } finally {
      setIsLoading(false);
    }
  };

  const togglePhase = (phaseId: string) => {
    setCollapsedPhases((prev) => ({ ...prev, [phaseId]: !prev[phaseId] }));
  };

  const targetRefEmpty =
    targetType === 'character'
      ? !targetUrl.trim()
      : targetType === 'snapshot'
        ? selectedSnapshot === null
        : selectedScenario === null;

  if (!track) {
    return (
      <div className="improvement-track">
        <h3 className="it-title">Трек улучшений</h3>
        <div className="it-empty-help">
          <p className="it-help-heading">Трек — это пошаговый план прокачки вашего персонажа до цели.</p>
          <ol className="it-help-steps">
            <li>Выберите вашего персонажа (источник): текущий анализ, снапшот или ссылка.</li>
            <li>Выберите цель: персонаж по ссылке с dwar.ru или сохранённый снапшот.</li>
            <li>Нажмите «Создать трек» — мы сравним персонажа с целью и построим шаги по приоритету.</li>
            <li>Отмечайте выполненные шаги или жмите «Пересчитать» после повторного анализа — прогресс обновится автоматически.</li>
          </ol>
        </div>
        <div className="it-source-selector">
          <div className="it-section-label">1. Ваш персонаж (источник):</div>
          <div className="it-source-modes">
            <label className={`it-smode ${sourceMode === 'current' ? 'active' : ''} ${!character && sourceMode === 'current' ? 'unavailable' : ''}`}>
              <input
                type="radio"
                name="it-source"
                checked={sourceMode === 'current'}
                onChange={() => setSourceMode('current')}
                disabled={!character}
              />
              Текущий анализ
            </label>
            <label className={`it-smode ${sourceMode === 'snapshot' ? 'active' : ''}`}>
              <input
                type="radio"
                name="it-source"
                checked={sourceMode === 'snapshot'}
                onChange={() => setSourceMode('snapshot')}
              />
              Снапшот
            </label>
            <label className={`it-smode ${sourceMode === 'url' ? 'active' : ''}`}>
              <input
                type="radio"
                name="it-source"
                checked={sourceMode === 'url'}
                onChange={() => setSourceMode('url')}
              />
              Ссылка
            </label>
          </div>
          {sourceMode === 'current' && character && (
            <div className="it-source-hero">
              <span className="it-hero-icon">🧙</span>
              <div className="it-hero-main">
                <span className="it-hero-name">{character.name}</span>
                <div className="it-hero-tags">
                  {character.race && <span className="it-hero-tag">{character.race}</span>}
                  {character.level && <span className="it-hero-tag">Ур. {character.level}</span>}
                  {character.rank && <span className="it-hero-tag">⚔️ {character.rank}</span>}
                  {character.clan && <span className="it-hero-tag">🛡️ {character.clan}</span>}
                  {character.flashvars_extra?.online === '1' ? (
                    <span className="it-hero-tag it-hero-online">● В сети</span>
                  ) : (
                    <span className="it-hero-tag it-hero-offline">○ Не в сети</span>
                  )}
                </div>
              </div>
            </div>
          )}
          {sourceMode === 'snapshot' && (
            <select
              className="it-select"
              value={sourceSnapshotId}
              onChange={(e) => setSourceSnapshotId(e.target.value)}
            >
              <option value="">Выберите снапшот</option>
              {sourceSnapshots.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.nick || s.name} ({new Date(s.analyzed_at).toLocaleDateString('ru')})
                </option>
              ))}
            </select>
          )}
          {sourceMode === 'url' && (
            <input
              type="text"
              className="it-url-input"
              placeholder="https://w1.dwar.ru/user_info.php?nick=ИмяПерсонажа"
              value={sourceUrl}
              onChange={(e) => setSourceUrl(e.target.value)}
            />
          )}
          {sourceMode === 'current' && !character && (
            <div className="it-source-warn">
              Нет активного анализа — выберите снапшот, ссылку или проанализируйте персонажа выше.
            </div>
          )}
        </div>

        <div className="it-target-selector">
          <div className="it-section-label">2. Цель (кем стать):</div>
          <div className="it-target-modes">
            <label className={`it-mode ${targetType === 'character' ? 'active' : ''}`}>
              <input
                type="radio"
                name="target-type"
                checked={targetType === 'character'}
                onChange={() => setTargetType('character')}
              />
              Персонаж по URL
            </label>
            <label className={`it-mode ${targetType === 'snapshot' ? 'active' : ''}`}>
              <input
                type="radio"
                name="target-type"
                checked={targetType === 'snapshot'}
                onChange={() => setTargetType('snapshot')}
              />
              Снапшот
            </label>
            <label
              className={`it-mode ${targetType === 'scenario' ? 'active' : ''}`}
              title={scenarioAvailable ? undefined : 'Сценарный анализ временно недоступен'}
            >
              <input
                type="radio"
                name="target-type"
                checked={targetType === 'scenario'}
                onChange={() => setTargetType('scenario')}
                disabled={!scenarioAvailable}
              />
              Сценарий
            </label>
          </div>

          {targetType === 'character' && (
            <input
              type="text"
              className="it-input"
              placeholder="https://w1.dwar.ru/user_info.php?nick=..."
              value={targetUrl}
              onChange={(e) => setTargetUrl(e.target.value)}
            />
          )}
          {targetType === 'snapshot' && (
            snapshots.length === 0 ? (
              <p className="it-placeholder">Нет сохранённых снапшотов для сравнения</p>
            ) : (
              <select
                className="it-select"
                value={selectedSnapshot ?? ''}
                onChange={(e) => setSelectedSnapshot(Number(e.target.value))}
              >
                <option value="" disabled>Выберите снапшот</option>
                {snapshots.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name} ({new Date(s.added_at).toLocaleDateString()})
                  </option>
                ))}
              </select>
            )
          )}
          {targetType === 'scenario' && (
            scenarioAvailable ? (
              scenarios.length === 0 ? (
                <p className="it-placeholder">Сценарии прокачки пока не созданы</p>
              ) : (
                <select
                  className="it-select"
                  value={selectedScenario ?? ''}
                  onChange={(e) => setSelectedScenario(Number(e.target.value))}
                >
                  <option value="" disabled>Выберите сценарий</option>
                  {scenarios.map((s) => (
                    <option key={s.id} value={s.id}>{s.name}</option>
                  ))}
                </select>
              )
            ) : (
              <p className="it-placeholder">Сценарный анализ временно недоступен — выберите персонажа или снапшот</p>
            )
          )}

          <label className="it-force-refresh">
            <input
              type="checkbox"
              checked={forceRefresh}
              onChange={(e) => setForceRefresh(e.target.checked)}
            />
            Перепроверить моего персонажа (по URL из профиля)
          </label>

          <button
            className="btn btn-primary btn-sm"
            onClick={handleGenerate}
            disabled={isLoading || targetRefEmpty || !sourceReady}
          >
            {isLoading ? 'Генерация...' : 'Создать трек'}
          </button>
          {(targetRefEmpty || !sourceReady) && (
            <p className="it-empty-hint">
              Выберите источник ({sourceReady ? '✓' : '—'}) и цель ({!targetRefEmpty ? '✓' : '—'}), чтобы создать трек.
            </p>
          )}
        </div>
      </div>
    );
  }

  const phasesList = track.phases || [];
  const stepsById = new Map(track.steps.map((s) => [s.id, s]));

  return (
    <div className="improvement-track">
      <div className="it-header">
        <h3 className="it-title">
          Трек улучшений: {dwarProfileLink(track.source_summary?.name) ?? (character?.name || 'персонаж')} →{' '}
          {dwarProfileLink(track.target_summary?.name) ?? 'цель'}
        </h3>
        <span className="it-power-gap" title="Суммарный взвешенный разрыв мощности">
          gap: {track.power_gap}
        </span>
        <button
          className="btn btn-primary btn-sm it-reevaluate"
          onClick={handleReEvaluate}
          disabled={isLoading}
          title="Сравнит вашего персонажа с зафиксированным таргетом и обновит статус шагов"
        >
          {isLoading ? '⏳ Пересчёт...' : '⟳ Пересчитать'}
        </button>
        <button
          className="btn btn-ghost btn-sm it-newtrack"
          onClick={() => setShowNewTrackConfirm(true)}
          title="Сбросить текущий трек и выбрать новый источник/цель"
        >
          ✚ Новый трек
        </button>
        <div className="it-progress">
          <div className="it-progress-bar">
            <div className="it-progress-fill" style={{ width: `${track.total_progress}%` }} />
          </div>
          <span className="it-progress-pct">{track.total_progress}%</span>
        </div>
      </div>

      <div className="it-summaries">
        <SummaryCard title="Source" summary={track.source_summary} />
        <SummaryCard title="Target" summary={track.target_summary} />
      </div>

      <AIAdvisorPanel trackId={track.id} />

      {resyncNotice && <div className="it-resync-notice">{resyncNotice}</div>}

      {phasesList.map((phase) => {
        const collapsed = collapsedPhases[phase.id];
        const phaseSteps = phase.step_ids
          .map((id) => stepsById.get(id))
          .filter((s): s is ImprovementStep => Boolean(s));
        return (
          <div key={phase.id} className="it-phase">
            <button className="it-phase-header" onClick={() => togglePhase(phase.id)}>
              <span className="it-phase-icon">{phaseIcons[phase.id] || '▸'}</span>
              <span className="it-phase-title">{phase.title}</span>
              <span className="it-phase-count">
                {phaseSteps.filter((s) => s.completed).length}/{phaseSteps.length}
              </span>
              <div className="it-phase-progress">
                <div className="it-phase-progress-bar">
                  <div className="it-phase-progress-fill" style={{ width: `${phase.progress_pct}%` }} />
                </div>
                <span className="it-phase-pct">{phase.progress_pct}%</span>
              </div>
              <span className="it-phase-chevron">{collapsed ? '▸' : '▾'}</span>
            </button>
            {!collapsed && (
              <div className="it-phase-steps">
                {phaseSteps.map((step) => (
                  <StepItem key={step.id} step={step} onToggle={handleToggle} />
                ))}
              </div>
            )}
          </div>
        );
      })}

      <button className="btn btn-ghost btn-sm it-diff-toggle" onClick={() => setShowDiff((v) => !v)}>
        {showDiff ? 'Скрыть сравнение' : 'Сравнить source ↔ target'}
      </button>
      {showDiff && (
        <DiffView steps={track.steps} source={track.source_summary} target={track.target_summary} />
      )}

      {showNewTrackConfirm && (
        <div className="modal-overlay" onClick={() => setShowNewTrackConfirm(false)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <h3>Начать новый трек?</h3>
            <p className="modal-hint">
              Текущий трек будет скрыт (он остаётся в базе и снапшотах). Чтобы не потерять прогресс
              шагов, создайте новый трек только когда готовы начать заново.
            </p>
            <div className="modal-actions">
              <button className="btn btn-ghost" onClick={() => setShowNewTrackConfirm(false)}>Отмена</button>
              <button
                className="btn btn-primary"
                onClick={() => { setShowNewTrackConfirm(false); setTrack(null); setResyncNotice(null); }}
              >
                Начать новый трек
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
