import {
  MarkdownBlock,
  MarkdownInline,
  MarkdownListItem,
  MarkdownTableRow,
  parseChatMarkdown
} from './ChatMarkdownParser';

const BODY_SIZE: number = 16;
const LIST_INDENT: number = 14;

/**
 * Native, read-only Markdown surface for DeepSeek messages.
 *
 * Each paragraph uses native spans so mixed styles wrap and copy as one text.
 */
@Component
export struct ChatMarkdown {
  @Prop @Watch('onContentChanged') content: string = '';
  @Prop foreground: string = '#172033';
  @Prop muted: string = '#667085';
  @Prop codeBackground: string = '#F1F5F9';
  @Prop accent: string = '#087EBA';
  @Prop rule: string = '#C6D6E6';

  @State blocks: Array<MarkdownBlock> = [];

  aboutToAppear(): void {
    this.reparse();
  }

  private onContentChanged(): void {
    this.reparse();
  }

  private reparse(): void {
    this.blocks = parseChatMarkdown(this.content);
  }

  private headingSize(level: number): number {
    if (level <= 1) {
      return 22;
    }
    if (level === 2) {
      return 19;
    }
    if (level === 3) {
      return 17;
    }
    if (level === 4) {
      return 16;
    }
    return 15;
  }

  @Builder
  private inlineText(
    inlines: Array<MarkdownInline>,
    fontSize: number,
    color: string,
    codeColor: string,
    heading: boolean
  ): void {
    Text() {
      ForEach(inlines, (item: MarkdownInline, index: number) => {
        if (item.kind === 'code') {
          Span(item.text)
            .fontFamily('monospace')
            .fontSize(fontSize - 1)
            .fontColor(codeColor);
        } else if (item.kind === 'bold' || heading) {
          Span(item.text).fontWeight(FontWeight.Bold);
        } else {
          Span(item.text);
        }
      }, (item: MarkdownInline, index: number) => String(index) + '-' + item.kind + '-' + item.text);
    }
    .width('100%')
    .fontSize(fontSize)
    .fontColor(color)
    .lineHeight(fontSize + 10)
    .copyOption(CopyOptions.LocalDevice);
  }

  @Builder
  private paragraph(block: MarkdownBlock): void {
    this.inlineText(block.inlines, BODY_SIZE, this.foreground, this.accent, false);
  }

  @Builder
  private heading(block: MarkdownBlock): void {
    this.inlineText(block.inlines, this.headingSize(block.level), this.foreground, this.accent, true);
  }

  @Builder
  private codeBlock(block: MarkdownBlock): void {
    Column({ space: 5 }) {
      if (block.language.length > 0) {
        Text(block.language)
          .fontSize(12)
          .fontColor(this.muted)
          .width('100%');
      }
      Text(block.code)
        .fontSize(14)
        .fontFamily('monospace')
        .fontColor(this.foreground)
        .lineHeight(22)
        .width('100%')
        .copyOption(CopyOptions.LocalDevice);
    }
    .width('100%')
    .padding({ left: 14, right: 14, top: 12, bottom: 12 })
    .backgroundColor(this.codeBackground)
    .borderRadius(12);
  }

  @Builder
  private listItem(item: MarkdownListItem): void {
    Row({ space: 7 }) {
      Text(item.marker)
        .fontSize(BODY_SIZE)
        .fontColor(this.muted)
        .width(22)
        .lineHeight(BODY_SIZE + 10)
        .textAlign(TextAlign.End);
      Column() {
        this.inlineText(item.inlines, BODY_SIZE, this.foreground, this.accent, false);
      }
      .layoutWeight(1);
    }
    .width('100%')
    .alignItems(VerticalAlign.Top)
    .padding({ left: Math.min(item.depth, 4) * LIST_INDENT });
  }

  @Builder
  private list(block: MarkdownBlock): void {
    Column({ space: 5 }) {
      ForEach(block.items, (item: MarkdownListItem, index: number) => {
        this.listItem(item);
      }, (item: MarkdownListItem, index: number) => String(index) + '-' + item.marker + '-' + item.raw);
    }
    .width('100%');
  }

  @Builder
  private quote(block: MarkdownBlock): void {
    Column() {
      this.inlineText(block.inlines, BODY_SIZE, this.muted, this.accent, false);
    }
    .width('100%')
    .padding({ left: 14, right: 10, top: 8, bottom: 8 })
    .backgroundColor(this.codeBackground)
    .border({ width: { left: 3 }, color: this.accent });
  }

  @Builder
  private tableCell(cells: Array<MarkdownInline>, header: boolean): void {
    Column() {
      this.inlineText(cells, 14, this.foreground, this.accent, header);
    }
    .layoutWeight(1)
    .padding({ left: 8, right: 8, top: 7, bottom: 7 })
    .backgroundColor(header ? this.codeBackground : Color.Transparent)
    .border({ width: { bottom: 1, right: 1 }, color: this.rule });
  }

  @Builder
  private tableRow(row: MarkdownTableRow, index: number): void {
    Row({ space: 0 }) {
      ForEach(row.cells, (cell: Array<MarkdownInline>, cellIndex: number) => {
        this.tableCell(cell, row.header);
      }, (cell: Array<MarkdownInline>, cellIndex: number) => String(index) + '-' + String(cellIndex));
    }
    .width('100%')
    .alignItems(VerticalAlign.Top);
  }

  @Builder
  private tableGrid(block: MarkdownBlock): void {
    Column({ space: 0 }) {
      ForEach(block.rows, (row: MarkdownTableRow, index: number) => {
        this.tableRow(row, index);
      }, (row: MarkdownTableRow, index: number) => String(index) + '-' + row.raw);
    }
    .width(block.rows[0].cells.length > 2 ? block.rows[0].cells.length * 128 : '100%')
    .border({ width: { left: 1, top: 1 }, color: this.rule });
  }

  @Builder
  private table(block: MarkdownBlock): void {
    if (block.rows[0].cells.length > 2) {
      Scroll() {
        this.tableGrid(block);
      }
      .scrollable(ScrollDirection.Horizontal)
      .scrollBar(BarState.Auto)
      .width('100%');
    } else {
      this.tableGrid(block);
    }
  }

  @Builder
  private renderBlock(block: MarkdownBlock): void {
    if (block.kind === 'heading') {
      this.heading(block);
    } else if (block.kind === 'code') {
      this.codeBlock(block);
    } else if (block.kind === 'bulletList' || block.kind === 'orderedList') {
      this.list(block);
    } else if (block.kind === 'quote') {
      this.quote(block);
    } else if (block.kind === 'table') {
      this.table(block);
    } else {
      this.paragraph(block);
    }
  }

  build(): void {
    Column({ space: 12 }) {
      ForEach(this.blocks, (block: MarkdownBlock) => {
        this.renderBlock(block);
      }, (block: MarkdownBlock) => block.key);
    }
    .width('100%');
  }
}

