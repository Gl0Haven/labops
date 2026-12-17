import { stateLabel } from '../data/OverviewPresentation';
import { StatusTone, statusTone, toneBackground, toneForeground } from '../data/StatusTone';
import { ThemeMode, ThemePalette, themePalette } from '../theme/Theme';
import { Radius, Space, Touch, TypeScale } from '../theme/Tokens';

/** Rounded state label coloured by its tone (运行中 / 失败 / 等待 …). */
@Component
export struct StatusChip {
  @Prop value: string = '';
  @Prop themeMode: ThemeMode = 'light';
  /** Optional display text; defaults to the localized state label. */
  @Prop label: string = '';

  private tone(): StatusTone {
    return statusTone(this.value);
  }

  build(): void {
    Text(this.label.length > 0 ? this.label : (this.value.length > 0 ? stateLabel(this.value) : '未报告'))
      .fontSize(TypeScale.caption)
      .fontWeight(FontWeight.Medium)
      .fontColor(toneForeground(this.tone(), themePalette(this.themeMode)))
      .padding({ left: 8, right: 8, top: 3, bottom: 3 })
      .backgroundColor(toneBackground(this.tone(), themePalette(this.themeMode)))
      .borderRadius(Radius.chip)
      .maxLines(1)
  }
}

/** Section title with an optional trailing detail. */
@Component
export struct SectionHeader {
  @Prop title: string = '';
  @Prop detail: string = '';
  @Prop themeMode: ThemeMode = 'light';

  build(): void {
    Row({ space: Space.sm }) {
      Text(this.title).fontSize(TypeScale.headline).fontWeight(FontWeight.Bold)
        .fontColor(themePalette(this.themeMode).textPrimary).layoutWeight(1)
      if (this.detail.length > 0) {
        Text(this.detail).fontSize(TypeScale.footnote).fontColor(themePalette(this.themeMode).textMuted)
          .constraintSize({ maxWidth: '60%' }).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
      }
    }.width('100%').padding({ left: 2, right: 2, top: Space.xxs })
  }
}

/** Centered illustration-free empty state with an optional single action. */
@Component
export struct EmptyState {
  icon: Resource = $r('sys.symbol.inbox');
  @Prop title: string = '';
  @Prop hint: string = '';
  @Prop actionLabel: string = '';
  @Prop busy: boolean = false;
  @Prop themeMode: ThemeMode = 'light';
  onAction: () => void = (): void => {};

  private colors(): ThemePalette {
    return themePalette(this.themeMode);
  }

  build(): void {
    Column({ space: Space.sm }) {
      Stack() {
        SymbolGlyph(this.icon).fontSize(26).fontColor([this.colors().textMuted])
      }.width(52).height(52).borderRadius(26).backgroundColor(this.colors().panelRaised)
      Text(this.title).fontSize(TypeScale.body).fontWeight(FontWeight.Medium)
        .fontColor(this.colors().textPrimary).textAlign(TextAlign.Center)
      if (this.hint.length > 0) {
        Text(this.hint).fontSize(TypeScale.footnote).fontColor(this.colors().textMuted)
          .textAlign(TextAlign.Center).lineHeight(18)
      }
      if (this.actionLabel.length > 0) {
        Button(this.actionLabel, { type: ButtonType.Capsule })
          .height(Touch.target).padding({ left: Space.xl, right: Space.xl }).margin({ top: Space.xxs })
          .fontSize(TypeScale.callout).fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
          .enabled(!this.busy).onClick(() => this.onAction())
      }
    }
    .width('100%').padding({ left: Space.xl, right: Space.xl, top: 28, bottom: 28 })
    .alignItems(HorizontalAlign.Center)
    .backgroundColor(this.colors().panelBackground).borderRadius(Radius.card)
  }
}

/** One option in a segmented control. */
export interface SegmentOption {
  value: string;
  label: string;
}

/**
 * Compact segmented control.  The parent owns the value; `onSelect` reports
 * the chosen option's value.
 */
@Component
export struct SegmentedChoice {
  @Prop options: Array<SegmentOption> = [];
  @Prop selected: string = '';
  @Prop enabledAll: boolean = true;
  @Prop themeMode: ThemeMode = 'light';
  onSelect: (value: string) => void = (_value: string): void => {};

  private colors(): ThemePalette {
    return themePalette(this.themeMode);
  }

  build(): void {
    Row({ space: Space.xxs }) {
      ForEach(this.options, (option: SegmentOption) => {
        Button({ type: ButtonType.Normal }) {
          Text(option.label).fontSize(TypeScale.callout)
            .fontWeight(this.selected === option.value ? FontWeight.Bold : FontWeight.Regular)
            .fontColor(this.selected === option.value ? this.colors().accent : this.colors().textSecondary)
            .maxLines(1)
        }
        .layoutWeight(1).height(38).padding(0).borderRadius(Radius.field)
        .backgroundColor(this.selected === option.value ? this.colors().panelBackground : Color.Transparent)
        .enabled(this.enabledAll)
        .accessibilityText(option.label + (this.selected === option.value ? '，已选中' : ''))
        .onClick(() => this.onSelect(option.value))
      }, (option: SegmentOption) => option.value + (this.selected === option.value ? '*' : ''))
    }
    .width('100%').padding(3).backgroundColor(this.colors().panelRaised).borderRadius(Radius.control)
  }
}

/** Label + value row used in settings and detail cards. */
@Component
export struct KeyValueRow {
  @Prop label: string = '';
  @Prop value: string = '';
  @Prop emphasis: boolean = false;
  @Prop themeMode: ThemeMode = 'light';

  build(): void {
    Row({ space: Space.md }) {
      Text(this.label).fontSize(TypeScale.callout).fontColor(themePalette(this.themeMode).textSecondary)
        .layoutWeight(1)
      Text(this.value).fontSize(TypeScale.callout).fontWeight(this.emphasis ? FontWeight.Bold : FontWeight.Medium)
        .fontColor(themePalette(this.themeMode).textPrimary).textAlign(TextAlign.End)
        .constraintSize({ maxWidth: '62%' }).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
    }.width('100%').constraintSize({ minHeight: 28 })
  }
}
