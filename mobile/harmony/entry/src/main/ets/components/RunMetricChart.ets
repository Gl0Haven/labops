import { MetricPoint, RunMetricSeries } from '../data/MobileV2Models';
import { ThemeMode, ThemePalette, themePalette } from '../theme/Theme';

const CHART_HEIGHT: number = 178;
const CHART_LEFT: number = 42;
const CHART_RIGHT: number = 12;
const CHART_TOP: number = 12;
const CHART_BOTTOM: number = 30;
const RECENT_POINT_LIMIT: number = 20;

function compactNumber(value: number): string {
  if (!Number.isFinite(value)) {
    return '—';
  }
  const magnitude: number = Math.abs(value);
  if (magnitude >= 1000 || (magnitude > 0 && magnitude < 0.001)) {
    return value.toExponential(3);
  }
  if (magnitude < 1) {
    return value.toFixed(4);
  }
  return value.toFixed(2);
}

function dateLabel(value: string): string {
  const text: string = value.trim();
  const time: Date = new Date(text);
  if (!Number.isFinite(time.getTime())) {
    return text.length > 0 ? text : '—';
  }
  return (time.getMonth() + 1) + '/' + time.getDate() + ' ' +
    time.getHours().toString().padStart(2, '0') + ':' + time.getMinutes().toString().padStart(2, '0') +
    ':' + time.getSeconds().toString().padStart(2, '0');
}

/**
 * A local, read-only metric chart.  One series is drawn at a time so loss,
 * throughput, and quality values never share an axis or imply a common unit.
 */
@Component
export struct RunMetricChart {
  @Prop @Watch('onRunChanged') runId: string = '';
  @Prop @Watch('onSeriesChanged') series: Array<RunMetricSeries> = [];
  @Prop @Watch('onThemeChanged') themeMode: ThemeMode = 'dark';

  @State selectedSeriesId: string = '';
  @State recentOnly: boolean = true;
  @State selectedPointIndex: number = -1;

  private settings: RenderingContextSettings = new RenderingContextSettings(true);
  private context: CanvasRenderingContext2D = new CanvasRenderingContext2D(this.settings);
  private canvasReady: boolean = false;
  private renderedXs: Array<number> = [];
  private selectedPointKey: string = '';

  aboutToAppear(): void {
    this.ensureSelection();
  }

  private pointKey(point: MetricPoint): string {
    return point.timestamp + '\u0000' + point.label;
  }

  private onSeriesChanged(): void {
    this.ensureSelection();
    this.restoreSelectedPoint();
    this.renderedXs = [];
    this.draw();
  }

  private onRunChanged(): void {
    this.selectedPointKey = '';
    this.selectedPointIndex = -1;
    this.draw();
  }

  private onThemeChanged(): void {
    this.draw();
  }

  private colors(): ThemePalette {
    return themePalette(this.themeMode);
  }

  private finitePoints(item: RunMetricSeries): Array<MetricPoint> {
    const result: Array<MetricPoint> = [];
    item.points.forEach((point: MetricPoint) => {
      if (Number.isFinite(point.value)) {
        result.push(point);
      }
    });
    return result;
  }

  private seriesWithData(): Array<RunMetricSeries> {
    const result: Array<RunMetricSeries> = [];
    this.series.forEach((item: RunMetricSeries) => {
      if (this.finitePoints(item).length > 0) {
        result.push(item);
      }
    });
    return result;
  }

  private ensureSelection(): void {
    const items: Array<RunMetricSeries> = this.seriesWithData();
    if (items.length === 0) {
      this.selectedSeriesId = '';
      this.selectedPointIndex = -1;
      this.selectedPointKey = '';
      return;
    }
    let found: boolean = false;
    items.forEach((item: RunMetricSeries) => {
      if (item.id === this.selectedSeriesId) {
        found = true;
      }
    });
    if (!found) {
      this.selectedSeriesId = items[0].id;
      this.selectedPointIndex = -1;
      this.selectedPointKey = '';
    }
  }

  private selectedSeries(): RunMetricSeries | undefined {
    const items: Array<RunMetricSeries> = this.seriesWithData();
    for (let index: number = 0; index < items.length; index += 1) {
      if (items[index].id === this.selectedSeriesId) {
        return items[index];
      }
    }
    return items.length > 0 ? items[0] : undefined;
  }

  private visiblePoints(item: RunMetricSeries | undefined): Array<MetricPoint> {
    if (item === undefined) {
      return [];
    }
    const points: Array<MetricPoint> = this.finitePoints(item);
    if (this.recentOnly && points.length > RECENT_POINT_LIMIT) {
      return points.slice(points.length - RECENT_POINT_LIMIT);
    }
    return points;
  }

  private selectedPoint(): MetricPoint | undefined {
    const points: Array<MetricPoint> = this.visiblePoints(this.selectedSeries());
    if (this.selectedPointIndex < 0 || this.selectedPointIndex >= points.length) {
      return undefined;
    }
    return points[this.selectedPointIndex];
  }

  private restoreSelectedPoint(): void {
    const points: Array<MetricPoint> = this.visiblePoints(this.selectedSeries());
    if (this.selectedPointKey.length === 0) {
      if (this.selectedPointIndex < 0 || this.selectedPointIndex >= points.length) {
        this.selectedPointIndex = -1;
      }
      return;
    }
    for (let index: number = 0; index < points.length; index += 1) {
      if (this.pointKey(points[index]) === this.selectedPointKey) {
        this.selectedPointIndex = index;
        return;
      }
    }
    this.selectedPointIndex = -1;
    this.selectedPointKey = '';
  }

  private selectedValueText(): string {
    const point: MetricPoint | undefined = this.selectedPoint();
    if (point === undefined) {
      return '点击曲线上的点查看精确值';
    }
    const label: string = point.label.trim().length > 0 ? point.label : '未标注点';
    const selected: RunMetricSeries | undefined = this.selectedSeries();
    const unit: string = selected !== undefined ? selected.unit.trim() : '';
    return '选中 · ' + label + ' · ' + (point.timestamp.trim().length > 0 ? point.timestamp : '时间未回传') +
      ' · ' + point.value.toString() + (unit.length > 0 ? ' ' + unit : '');
  }

  private rangeText(): string {
    const points: Array<MetricPoint> = this.visiblePoints(this.selectedSeries());
    if (points.length === 0) {
      return '无可绘制数据';
    }
    let minimum: number = points[0].value;
    let maximum: number = points[0].value;
    points.forEach((point: MetricPoint) => {
      minimum = Math.min(minimum, point.value);
      maximum = Math.max(maximum, point.value);
    });
    const selected: RunMetricSeries | undefined = this.selectedSeries();
    const unit: string = selected !== undefined ? selected.unit.trim() : '';
    return 'min ' + compactNumber(minimum) + ' · max ' + compactNumber(maximum) +
      (unit.length > 0 ? ' · ' + unit : '');
  }

  private selectSeries(id: string): void {
    this.selectedSeriesId = id;
    this.selectedPointIndex = -1;
    this.selectedPointKey = '';
    this.draw();
  }

  private selectPoint(x: number): void {
    if (this.renderedXs.length === 0) {
      return;
    }
    let nearest: number = 0;
    let distance: number = Math.abs(this.renderedXs[0] - x);
    for (let index: number = 1; index < this.renderedXs.length; index += 1) {
      const nextDistance: number = Math.abs(this.renderedXs[index] - x);
      if (nextDistance < distance) {
        nearest = index;
        distance = nextDistance;
      }
    }
    this.selectedPointIndex = nearest;
    const points: Array<MetricPoint> = this.visiblePoints(this.selectedSeries());
    if (nearest < points.length) {
      this.selectedPointKey = this.pointKey(points[nearest]);
    }
    this.draw();
  }

  private isSeriesSelected(item: RunMetricSeries, index: number): boolean {
    return item.id === this.selectedSeriesId || (this.selectedSeriesId.length === 0 && index === 0);
  }

  private draw(): void {
    if (!this.canvasReady) {
      return;
    }
    const width: number = this.context.width;
    const height: number = this.context.height;
    if (width <= CHART_LEFT + CHART_RIGHT || height <= CHART_TOP + CHART_BOTTOM) {
      return;
    }
    this.context.clearRect(0, 0, width, height);
    this.context.fillStyle = this.colors().chartBackground;
    this.context.fillRect(0, 0, width, height);

    const points: Array<MetricPoint> = this.visiblePoints(this.selectedSeries());
    this.renderedXs = [];
    if (points.length === 0) {
      this.selectedPointIndex = -1;
      this.selectedPointKey = '';
      this.context.fillStyle = this.colors().chartAxis;
      this.context.font = '12px sans-serif';
      this.context.fillText('无可绘制轨迹', CHART_LEFT, height / 2);
      return;
    }

    let minimum: number = points[0].value;
    let maximum: number = points[0].value;
    points.forEach((point: MetricPoint) => {
      minimum = Math.min(minimum, point.value);
      maximum = Math.max(maximum, point.value);
    });
    if (minimum === maximum) {
      const padding: number = Math.max(Math.abs(minimum) * 0.05, 1);
      minimum -= padding;
      maximum += padding;
    }
    const plotWidth: number = width - CHART_LEFT - CHART_RIGHT;
    const plotHeight: number = height - CHART_TOP - CHART_BOTTOM;
    const valueRange: number = maximum - minimum;

    this.context.font = '10px sans-serif';
    this.context.textAlign = 'right';
    this.context.textBaseline = 'middle';
    for (let grid: number = 0; grid <= 4; grid += 1) {
      const y: number = CHART_TOP + plotHeight * grid / 4;
      this.context.strokeStyle = this.colors().chartGrid;
      this.context.lineWidth = 1;
      this.context.beginPath();
      this.context.moveTo(CHART_LEFT, y);
      this.context.lineTo(width - CHART_RIGHT, y);
      this.context.stroke();
      this.context.fillStyle = this.colors().chartAxis;
      this.context.fillText(compactNumber(maximum - valueRange * grid / 4), CHART_LEFT - 6, y);
    }

    this.context.strokeStyle = this.colors().accent;
    this.context.lineWidth = 2;
    this.context.beginPath();
    const times: Array<number> = points.map((point: MetricPoint) => Date.parse(point.timestamp));
    const duration: number = times[times.length - 1] - times[0];
    const timeAxis: boolean = duration > 0 && times.every((stamp: number) => Number.isFinite(stamp));
    points.forEach((point: MetricPoint, index: number) => {
      const fraction: number = timeAxis ? (times[index] - times[0]) / duration :
        (points.length === 1 ? 0.5 : index / (points.length - 1));
      const x: number = CHART_LEFT + plotWidth * fraction;
      const y: number = CHART_TOP + (maximum - point.value) / valueRange * plotHeight;
      this.renderedXs.push(x);
      if (index === 0) {
        this.context.moveTo(x, y);
      } else {
        this.context.lineTo(x, y);
      }
    });
    this.context.stroke();

    this.context.fillStyle = this.colors().accent;
    points.forEach((point: MetricPoint, index: number) => {
      const x: number = this.renderedXs[index];
      const y: number = CHART_TOP + (maximum - point.value) / valueRange * plotHeight;
      this.context.beginPath();
      this.context.arc(x, y, index === this.selectedPointIndex ? 5 : 3, 0, Math.PI * 2);
      this.context.fill();
    });

    this.context.font = '10px sans-serif';
    this.context.fillStyle = this.colors().chartAxis;
    this.context.textBaseline = 'alphabetic';
    this.context.textAlign = 'left';
    this.context.fillText(dateLabel(points[0].timestamp), CHART_LEFT, height - 8);
    this.context.textAlign = 'right';
    this.context.fillText(dateLabel(points[points.length - 1].timestamp), width - CHART_RIGHT, height - 8);
  }

  build(): void {
    Column({ space: 6 }) {
      if (this.seriesWithData().length === 0) {
        Text('这个时段还没有训练指标')
          .fontSize(11).fontColor(this.colors().textMuted).width('100%');
      } else {
        Scroll() {
          Row({ space: 6 }) {
            ForEach(this.seriesWithData(), (item: RunMetricSeries, index: number) => {
              Button(item.label + (item.unit.trim().length > 0 ? ' · ' + item.unit : ''), { type: ButtonType.Capsule })
                .fontSize(12)
                .fontColor(this.isSeriesSelected(item, index) ? this.colors().pageBackground : this.colors().accent)
                .backgroundColor(this.isSeriesSelected(item, index) ? this.colors().accent : this.colors().accentSoft)
                .onClick(() => this.selectSeries(item.id));
            }, (item: RunMetricSeries) => item.id);
          }
        }.scrollable(ScrollDirection.Horizontal).scrollBar(BarState.Off).width('100%').height(34)

        Row({ space: 6 }) {
          Button('最近 20', { type: ButtonType.Capsule }).fontSize(12)
            .fontColor(this.recentOnly ? this.colors().pageBackground : this.colors().textSecondary)
            .backgroundColor(this.recentOnly ? this.colors().teal : this.colors().panelMuted)
            .onClick(() => {
              this.recentOnly = true;
              this.selectedPointIndex = -1;
              this.selectedPointKey = '';
              this.draw();
            });
          Button('全部', { type: ButtonType.Capsule }).fontSize(12)
            .fontColor(!this.recentOnly ? this.colors().pageBackground : this.colors().textSecondary)
            .backgroundColor(!this.recentOnly ? this.colors().teal : this.colors().panelMuted)
            .onClick(() => {
              this.recentOnly = false;
              this.selectedPointIndex = -1;
              this.selectedPointKey = '';
              this.draw();
            });
          Text(this.rangeText()).fontSize(12).fontColor(this.colors().textSecondary).layoutWeight(1).textAlign(TextAlign.End);
        }.width('100%')

        Canvas(this.context)
          .width('100%')
          .height(CHART_HEIGHT)
          .backgroundColor(this.colors().chartBackground)
          .borderRadius(8)
          .onReady(() => {
            this.canvasReady = true;
            this.draw();
          })
          .onClick((event: ClickEvent) => this.selectPoint(event.x));

        Text(this.selectedValueText()).fontSize(11).fontColor(this.colors().textPrimary).width('100%');
      }
    }.width('100%');
  }
}
