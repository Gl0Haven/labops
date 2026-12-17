import { OverviewItem } from '../data/MobileClient';
import { ThemePalette, themePalette } from '../theme/Theme';
import {
  OverviewCategory,
  OverviewDetailField,
  categoryLabel,
  categoryStateLabel,
  categoryStateMeaning,
  isConcealedOverviewItem,
  overviewDetailFields
} from '../data/OverviewPresentation';

import { localDateTime } from '../data/Format';

/**
 * The details surface is a read-only native content cover.  The parent owns
 * its visibility and close callback, so the system Back action and the
 * explicit close button share the same state transition.
 */
@Component
export struct OverviewDetailsPanel {
  @Prop item: OverviewItem = { title: '', state: '' };
  @Prop category: OverviewCategory = 'tasks';
  @Prop palette: ThemePalette = themePalette('light');
  onClose: () => void = (): void => {};

  private fields(): Array<OverviewDetailField> {
    return overviewDetailFields(this.item, this.category);
  }

  private fieldValue(field: OverviewDetailField): string {
    if (field.label === '创建时间' || field.label === '开始时间' || field.label === '更新时间') {
      const formatted: string = localDateTime(field.value);
      return formatted.length > 0 ? formatted : field.value;
    }
    return field.value;
  }

  @Builder
  private metadata(): void {
    if (this.fields().length > 0) {
      Column() {
        ForEach(this.fields(), (field: OverviewDetailField, index: number) => {
          if (index > 0) {
            Divider().strokeWidth(0.7).color(this.palette.border)
          }
          Row({ space: 12 }) {
            Text(field.label).fontSize(13).fontColor(this.palette.textMuted).width(66)
            Text(this.fieldValue(field)).fontSize(14).fontColor(this.palette.textPrimary)
              .lineHeight(21).layoutWeight(1)
          }.width('100%').padding({ top: 12, bottom: 12 }).alignItems(VerticalAlign.Top)
        }, (field: OverviewDetailField) => field.label + '-' + field.value)
      }.width('100%').padding({ left: 16, right: 16 }).backgroundColor(this.palette.panelBackground).borderRadius(16)
    } else {
      Text(isConcealedOverviewItem(this.item) ? '详情已隐藏' : '暂无附加详情').fontSize(14)
        .fontColor(this.palette.textSecondary).width('100%').padding(16)
        .backgroundColor(this.palette.panelBackground).borderRadius(16)
    }
  }

  build(): void {
    Column() {
      Row({ space: 10 }) {
        Text(categoryLabel(this.category) + '详情').fontSize(21).fontWeight(FontWeight.Bold)
          .fontColor(this.palette.textPrimary).layoutWeight(1)
        Button('关闭', { type: ButtonType.Capsule }).height(44).fontSize(13)
          .fontColor(this.palette.accent).backgroundColor(this.palette.accentSoft).onClick(() => this.onClose())
      }.width('100%')
      Scroll() {
        Column({ space: 12 }) {
          Column({ space: 9 }) {
            Text(this.item.title || '未命名内容').fontSize(23).fontWeight(FontWeight.Bold)
              .lineHeight(31).fontColor(this.palette.textPrimary).width('100%')
            Text(categoryStateLabel(this.category, this.item.state)).fontSize(13).fontWeight(FontWeight.Medium)
              .fontColor(this.palette.accent).padding({ left: 9, right: 9, top: 4, bottom: 4 })
              .backgroundColor(this.palette.panelBackground).borderRadius(8)
            Text(categoryStateMeaning(this.category, this.item.state)).fontSize(13)
              .fontColor(this.palette.textSecondary).width('100%').lineHeight(20)
          }.width('100%').alignItems(HorizontalAlign.Start).padding(17)
            .backgroundColor(this.palette.accentSoft).borderRadius(18)
          this.metadata()
        }.width('100%').padding({ top: 14, bottom: 24 })
      }.scrollBar(BarState.Off).layoutWeight(1)
    }.width('100%').height('100%').padding({ left: 16, right: 16, top: 18, bottom: 12 })
      .backgroundColor(this.palette.pageBackground)
  }
}
