import { clampPercent, DeviceTelemetry, GpuTelemetry } from '../data/MobileV2Models';
import { byteRate, friendlyTime, reading } from '../data/Format';
import { ThemeMode, ThemePalette, themePalette } from '../theme/Theme';
import { Radius, Space, Touch, TypeScale } from '../theme/Tokens';
import { EmptyState, SectionHeader, StatusChip } from './Common';

export const EMPTY_DEVICE: DeviceTelemetry = {
  name: '', state: '', updatedAt: '', cpuPct: NaN, memoryPct: NaN, diskPct: NaN,
  networkInBps: NaN, networkOutBps: NaN, gpus: []
};

/** Utilization above this share is drawn in the warning tone. */
const HOT_PERCENT: number = 90;

/**
 * Read-only host telemetry: CPU, memory, disk, network and each GPU.
 * The parent owns fetching; this view only renders the last snapshot.
 */
@Component
export struct DevicePanel {
  @Prop device: DeviceTelemetry = EMPTY_DEVICE;
  @Prop available: boolean = false;
  @Prop source: string = '';
  @Prop busy: boolean = false;
  @Prop themeMode: ThemeMode = 'light';
  onRefresh: () => void = (): void => {};

  private colors(): ThemePalette {
    return themePalette(this.themeMode);
  }

  private meterTone(value: number, normal: string): string {
    return Number.isFinite(value) && value >= HOT_PERCENT ? this.colors().warning : normal;
  }

  @Builder
  private meter(label: string, value: number, tone: string) {
    Column({ space: Space.xs }) {
      Row() {
        Text(label).fontSize(TypeScale.callout).fontColor(this.colors().textSecondary).layoutWeight(1)
        Text(reading(value, 1, '%')).fontSize(TypeScale.body).fontWeight(FontWeight.Medium)
          .fontColor(this.colors().textPrimary)
      }.width('100%')
      Progress({ value: Number.isFinite(value) && value >= 0 ? clampPercent(value) : 0, total: 100,
        type: ProgressType.Linear })
        .width('100%').color(this.meterTone(value, tone)).backgroundColor(this.colors().panelRaised)
        .style({ strokeWidth: 6, strokeRadius: 3 })
    }.width('100%')
    .accessibilityGroup(true).accessibilityText(label + ' ' + reading(value, 1, '%'))
  }

  @Builder
  private rate(icon: Resource, title: string, value: number) {
    Column({ space: Space.xxs }) {
      Row({ space: Space.xs }) {
        SymbolGlyph(icon).fontSize(14).fontColor([this.colors().teal])
        Text(title).fontSize(TypeScale.footnote).fontColor(this.colors().textSecondary)
      }
      Text(byteRate(value)).fontSize(TypeScale.headline).fontWeight(FontWeight.Medium)
        .fontColor(this.colors().textPrimary)
    }.layoutWeight(1).alignItems(HorizontalAlign.Start)
  }

  @Builder
  private gpuCard(gpu: GpuTelemetry, index: number) {
    Column({ space: Space.md }) {
      Row({ space: Space.sm }) {
        Text('GPU ' + String(index + 1)).fontSize(TypeScale.headline).fontWeight(FontWeight.Bold)
          .fontColor(this.colors().textPrimary).layoutWeight(1)
        Text(reading(gpu.temperatureC, 0, ' °C')).fontSize(TypeScale.callout)
          .fontColor(this.meterTone(gpu.temperatureC, this.colors().textSecondary))
        Text(reading(gpu.powerW, 0, ' W')).fontSize(TypeScale.callout).fontColor(this.colors().textSecondary)
      }.width('100%')
      this.meter('利用率', gpu.utilizationPct, this.colors().teal)
      this.meter('显存 ' + reading(gpu.memoryUsedMiB / 1024, 1, '') + ' / ' + reading(gpu.memoryTotalMiB / 1024, 1, ' GiB'),
        gpu.memoryTotalMiB > 0 ? gpu.memoryUsedMiB / gpu.memoryTotalMiB * 100 : NaN, this.colors().purple)
      if (gpu.uuid.length > 0) {
        Text(gpu.uuid).fontSize(TypeScale.caption).fontColor(this.colors().textMuted).width('100%')
          .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
      }
    }.width('100%').padding(Space.lg).backgroundColor(this.colors().panelBackground).borderRadius(Radius.card)
  }

  build(): void {
    Column({ space: Space.md }) {
      if (!this.available) {
        EmptyState({
          icon: $r('sys.symbol.desktop'), title: '暂时没有设备数据', hint: '确认电脑端监测已开启，再下拉或点按刷新。',
          actionLabel: '重新读取', busy: this.busy, themeMode: this.themeMode, onAction: (): void => this.onRefresh()
        })
      } else {
        Column({ space: Space.md }) {
          Row({ space: Space.md }) {
            Stack() {
              SymbolGlyph($r('sys.symbol.desktop')).fontSize(22).fontColor([this.colors().accent])
            }.width(44).height(44).borderRadius(Radius.control).backgroundColor(this.colors().accentSoft)
            Column({ space: 2 }) {
              Text(this.device.name || '配对电脑').fontSize(TypeScale.title3).fontWeight(FontWeight.Bold)
                .fontColor(this.colors().textPrimary).maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
              Text(this.device.updatedAt ? friendlyTime(this.device.updatedAt) + ' 采样' : '采样时间未报告')
                .fontSize(TypeScale.footnote).fontColor(this.colors().textMuted)
            }.alignItems(HorizontalAlign.Start).layoutWeight(1)
            StatusChip({ value: this.device.state, themeMode: this.themeMode })
          }.width('100%')
          this.meter('CPU', this.device.cpuPct, this.colors().accent)
          this.meter('内存', this.device.memoryPct, this.colors().purple)
          this.meter('磁盘', this.device.diskPct, this.colors().teal)
          Divider().strokeWidth(0.7).color(this.colors().border)
          Row({ space: Space.lg }) {
            this.rate($r('sys.symbol.arrow_down_left'), '下行', this.device.networkInBps)
            this.rate($r('sys.symbol.arrow_up_right'), '上行', this.device.networkOutBps)
          }.width('100%')
        }.width('100%').padding(Space.lg).backgroundColor(this.colors().panelBackground).borderRadius(Radius.card)

        SectionHeader({ title: 'GPU', detail: this.device.gpus.length > 0 ? String(this.device.gpus.length) + ' 块' : '',
          themeMode: this.themeMode })
        if (this.device.gpus.length > 0) {
          ForEach(this.device.gpus, (gpu: GpuTelemetry, index: number) => this.gpuCard(gpu, index),
            (gpu: GpuTelemetry, index: number) => String(index) + gpu.uuid + JSON.stringify(gpu))
        } else {
          Text('电脑没有返回 GPU 详情').fontSize(TypeScale.callout).fontColor(this.colors().textMuted).width('100%')
            .padding({ left: 2 })
        }
        if (this.source.length > 0) {
          Text('数据来源 · ' + this.source).fontSize(TypeScale.caption).fontColor(this.colors().textMuted)
            .width('100%').padding({ left: 2, top: Space.xxs })
        }
      }
    }.width('100%').padding({ left: Space.page, right: Space.page, top: Space.sm, bottom: Space.xxl })
    .constraintSize({ minHeight: Touch.target })
  }
}
