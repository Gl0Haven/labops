import { EtaEstimate, RunTelemetry } from '../data/MobileV2Models';
import { RunForecast, finishLabel, forecastReason, remainingLabel } from '../data/RunTiming';
import { ThemeMode, ThemePalette, themePalette } from '../theme/Theme';

export function scopeTitle(scope: string): string {
  if (scope === 'trial') return '当前组合';
  return scope === 'stage' ? '当前阶段' : '整项实验';
}

export function forecastAvailable(row: RunForecast): boolean {
  return Number.isFinite(row.remainingSeconds) && row.remainingSeconds >= 0 &&
    row.status !== 'unavailable' && row.status !== 'stale' && row.status !== 'complete';
}

function monitorForecast(scope: string, legacy: EtaEstimate, end: string, snapshot: string): RunForecast {
  const base = Date.parse(snapshot);
  let finish = end;
  let seconds = legacy.etaSeconds;
  if (seconds < 0 && Number.isFinite(Date.parse(end)) && Number.isFinite(base) &&
    legacy.status === 'estimated' && Date.parse(end) >= base) {
    seconds = Math.ceil((Date.parse(end) - base) / 1000);
  }
  if (!finish && seconds >= 0 && Number.isFinite(base)) {
    finish = new Date(base + seconds * 1000).toISOString();
  }
  return {
    scope: scope, status: legacy.status, remainingSeconds: seconds, estimatedFinishAt: finish,
    reason: legacy.reason, basis: legacy.basis, sampleCount: legacy.sampleCount, confidence: legacy.confidence,
    rangeLowSeconds: legacy.rangeLowSeconds, rangeHighSeconds: legacy.rangeHighSeconds
  };
}

export function runForecastRows(run: RunTelemetry, snapshot: string): Array<RunForecast> {
  const scoped = run.etaScopes;
  const rows: Array<RunForecast> = [];
  if (scoped?.trial) rows.push(scoped.trial);
  rows.push(scoped?.stage ?? monitorForecast('stage', run.eta.stage, run.eta.phaseEndAt, snapshot));
  rows.push(scoped?.experiment ?? monitorForecast('experiment', run.eta.experiment, run.eta.experimentEndAt, snapshot));
  if (run.freshness?.state.toLowerCase() === 'stale') {
    return rows.map((row: RunForecast): RunForecast => {
      return { scope: row.scope, status: 'unavailable', remainingSeconds: -1, estimatedFinishAt: '',
        reason: 'telemetry_stale', basis: '', sampleCount: 0, confidence: 0,
        rangeLowSeconds: -1, rangeHighSeconds: -1, remainingStageCount: row.remainingStageCount };
    });
  }
  return rows;
}

export function forecastValueLabel(row: RunForecast): string {
  if (row.status === 'complete') return '已完成';
  if (!forecastAvailable(row)) return '待估算';
  if (row.remainingSeconds === 0 || row.remainingSeconds < 60) return remainingLabel(row.remainingSeconds);
  const rough: boolean = row.basis === 'matched_stage_history' ||
    (row.scope === 'stage' && row.confidence > 0 && row.confidence < 0.5);
  return (rough ? '粗估 ' : '约 ') + remainingLabel(row.remainingSeconds);
}

export function forecastNote(row: RunForecast, snapshot: string): string {
  if (row.status === 'complete') return '';
  if (!forecastAvailable(row)) {
    const stages = row.remainingStageCount;
    if (row.reason === 'remaining_stage_durations_unknown' && stages !== undefined && stages > 0) {
      return '之后还有 ' + String(stages) + ' 个阶段，部分用时未知';
    }
    return forecastReason(row.reason);
  }
  const finish = finishLabel(row.estimatedFinishAt, snapshot);
  const notes: Array<string> = [];
  if (finish) notes.push('预计' + finish + ' 结束');
  if (row.rangeLowSeconds >= 0 && row.rangeHighSeconds > row.rangeLowSeconds) {
    const low = remainingLabel(row.rangeLowSeconds);
    const high = remainingLabel(row.rangeHighSeconds);
    if (low !== high) notes.push('参考范围 ' + low + ' – ' + high);
  }
  return notes.join(' · ');
}

function basisLabel(row: RunForecast): string {
  if (row.basis === 'matched_stage_history') return '参照已完成的相似阶段';
  if (row.basis === 'epoch_checkpoint_intervals') return '按已完成 Epoch 的间隔估算';
  if (row.basis === 'progress_history') return '按近期进度变化估算';
  return '';
}

@Component
export struct RunTimingPanel {
  @Prop rows: Array<RunForecast> = [];
  @Prop snapshot: string = '';
  @Prop themeMode: ThemeMode = 'light';

  private colors(): ThemePalette {
    return themePalette(this.themeMode);
  }

  build(): void {
    Column({ space: 9 }) {
      Text('剩余时间').fontSize(14).fontWeight(FontWeight.Medium).fontColor(this.colors().textSecondary)
      ForEach(this.rows, (row: RunForecast, index: number) => {
        Column({ space: 4 }) {
          if (index > 0) {
            Divider().color(this.colors().border).margin({ bottom: 5 })
          }
          Row({ space: 10 }) {
            Text(scopeTitle(row.scope)).fontSize(15).fontColor(this.colors().textPrimary).layoutWeight(1)
            Text(forecastValueLabel(row)).fontSize(forecastAvailable(row) ? 19 : 14).fontWeight(FontWeight.Medium)
              .fontColor(forecastAvailable(row) ? this.colors().accent : this.colors().textMuted)
          }.width('100%')
          if (forecastNote(row, this.snapshot)) {
            Text(forecastNote(row, this.snapshot)).fontSize(12).fontColor(this.colors().textSecondary).width('100%')
          }
          if (forecastAvailable(row) && basisLabel(row)) {
            Text(basisLabel(row)).fontSize(11).fontColor(this.colors().textMuted).width('100%')
          }
        }.alignItems(HorizontalAlign.Start).width('100%')
      }, (row: RunForecast) => JSON.stringify(row))
    }.alignItems(HorizontalAlign.Start).width('100%')
  }
}
