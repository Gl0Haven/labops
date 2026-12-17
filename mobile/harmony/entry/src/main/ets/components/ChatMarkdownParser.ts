/**
 * A deliberately small, data-only Markdown parser for the native chat view.
 *
 * This is not an HTML Markdown converter.  It keeps unsupported syntax as
 * ordinary text so the ArkUI renderer never has to interpret markup or launch
 * links.  The parser is kept separate from the component so it can be tested
 * with Node without a Harmony runtime.
 */

export type MarkdownInlineKind = 'text' | 'bold' | 'code';
export type MarkdownBlockKind = 'paragraph' | 'heading' | 'bulletList' | 'orderedList' | 'quote' | 'code' | 'table';

export interface MarkdownInline {
  kind: MarkdownInlineKind;
  text: string;
}

export interface MarkdownListItem {
  marker: string;
  depth: number;
  raw: string;
  inlines: Array<MarkdownInline>;
}

export interface MarkdownTableRow {
  header: boolean;
  raw: string;
  cells: Array<Array<MarkdownInline>>;
}

export interface MarkdownBlock {
  key: string;
  kind: MarkdownBlockKind;
  raw: string;
  text: string;
  level: number;
  language: string;
  code: string;
  inlines: Array<MarkdownInline>;
  items: Array<MarkdownListItem>;
  rows: Array<MarkdownTableRow>;
}

interface FenceStart {
  marker: string;
  length: number;
  language: string;
}

interface ListMarker {
  indent: number;
  marker: string;
  ordered: boolean;
  text: string;
}

function repeatCharacter(value: string, count: number): string {
  let result: string = '';
  for (let index: number = 0; index < count; index += 1) {
    result += value;
  }
  return result;
}

function leadingWhitespaceCount(value: string): number {
  let count: number = 0;
  while (count < value.length && (value[count] === ' ' || value[count] === '\t')) {
    count += 1;
  }
  return count;
}

function emptyBlock(kind: MarkdownBlockKind, raw: string): MarkdownBlock {
  return {
    key: '',
    kind: kind,
    raw: raw,
    text: '',
    level: 0,
    language: '',
    code: '',
    inlines: [],
    items: [],
    rows: []
  };
}

function appendInline(target: Array<MarkdownInline>, kind: MarkdownInlineKind, text: string): void {
  if (text.length === 0) {
    return;
  }
  const previous: MarkdownInline | undefined = target.length > 0 ? target[target.length - 1] : undefined;
  if (previous !== undefined && previous.kind === kind) {
    previous.text += text;
    return;
  }
  target.push({ kind: kind, text: text });
}

function escapedAt(value: string, index: number): boolean {
  let slashCount: number = 0;
  for (let cursor: number = index - 1; cursor >= 0 && value[cursor] === '\\'; cursor -= 1) {
    slashCount += 1;
  }
  return slashCount % 2 === 1;
}

function closingDelimiter(source: string, delimiter: string, from: number): number {
  let cursor: number = source.indexOf(delimiter, from);
  while (cursor >= 0) {
    if (!escapedAt(source, cursor)) {
      return cursor;
    }
    cursor = source.indexOf(delimiter, cursor + delimiter.length);
  }
  return -1;
}

function inlineDelimiter(source: string, index: number): string {
  const pair: string = source.slice(index, index + 2);
  if (pair === '**' || pair === '__') {
    return pair;
  }
  return '';
}

function parseInlineDepth(source: string, depth: number): Array<MarkdownInline> {
  const result: Array<MarkdownInline> = [];
  let plain: string = '';
  let index: number = 0;
  const maxDepth: number = 4;

  const flushPlain = (): void => {
    if (plain.length > 0) {
      appendInline(result, 'text', plain);
      plain = '';
    }
  };

  while (index < source.length) {
    const current: string = source[index];
    if (current === '\\' && index + 1 < source.length) {
      const escaped: string = source[index + 1];
      if ('\\`*_{}[]()#+-.!|>'.indexOf(escaped) >= 0) {
        plain += escaped;
        index += 2;
        continue;
      }
    }

    if (current === '`') {
      let runLength: number = 1;
      while (index + runLength < source.length && source[index + runLength] === '`') {
        runLength += 1;
      }
      const delimiter: string = repeatCharacter('`', runLength);
      const close: number = closingDelimiter(source, delimiter, index + runLength);
      if (close >= index + runLength) {
        flushPlain();
        appendInline(result, 'code', source.slice(index + runLength, close));
        index = close + runLength;
        continue;
      }
      plain += delimiter;
      index += runLength;
      continue;
    }

    const delimiter: string = inlineDelimiter(source, index);
    if (delimiter.length > 0 && depth < maxDepth) {
      const close: number = closingDelimiter(source, delimiter, index + delimiter.length);
      if (close > index + delimiter.length) {
        flushPlain();
        // The nested result is bold as a whole.  Preserve code spans inside it
        // while marking ordinary nested text bold.
        const nested: Array<MarkdownInline> = parseInlineDepth(source.slice(index + delimiter.length, close), depth + 1);
        nested.forEach((item: MarkdownInline) => {
          appendInline(result, item.kind === 'code' ? 'code' : 'bold', item.text);
        });
        index = close + delimiter.length;
        continue;
      }
    }

    plain += current;
    index += 1;
  }
  flushPlain();
  if (result.length === 0) {
    result.push({ kind: 'text', text: '' });
  }
  return result;
}

/** Parse the supported inline subset without interpreting HTML or links. */
export function parseInline(source: string): Array<MarkdownInline> {
  return parseInlineDepth(source, 0);
}

function fenceStart(line: string): FenceStart | undefined {
  const match: RegExpMatchArray | null = line.match(/^\s{0,3}(`{3,}|~{3,})(.*)$/);
  if (match === null) {
    return undefined;
  }
  const marker: string = match[1][0];
  const languageText: string = match[2].trim();
  const languageParts: Array<string> = languageText.length > 0 ? languageText.split(/\s+/) : [];
  return {
    marker: marker,
    length: match[1].length,
    language: languageParts.length > 0 ? languageParts[0] : ''
  };
}

function isFenceClose(line: string, fence: FenceStart): boolean {
  const match: RegExpMatchArray | null = line.match(/^\s{0,3}(`{3,}|~{3,})\s*$/);
  if (match === null) {
    return false;
  }
  return match[1][0] === fence.marker && match[1].length >= fence.length;
}

function headingText(value: string): string {
  let result: string = value.trim();
  result = result.replace(/[ \t]+#+[ \t]*$/, '');
  return result;
}

function listMarker(line: string): ListMarker | undefined {
  const match: RegExpMatchArray | null = line.match(/^(\s{0,20})([-+*]|\d+[.)])\s+(.*)$/);
  if (match === null) {
    return undefined;
  }
  return {
    indent: match[1].length,
    marker: match[2],
    ordered: /^\d/.test(match[2]),
    text: match[3]
  };
}

function isTableCandidate(line: string): boolean {
  return line.indexOf('|') >= 0 && line.trim().length > 0;
}

function splitTableCells(line: string): Array<string> {
  let value: string = line.trim();
  if (value.startsWith('|')) {
    value = value.slice(1);
  }
  if (value.endsWith('|') && !escapedAt(value, value.length - 1)) {
    value = value.slice(0, value.length - 1);
  }
  const cells: Array<string> = [];
  let cell: string = '';
  let index: number = 0;
  while (index < value.length) {
    const current: string = value[index];
    if (current === '\\' && index + 1 < value.length && value[index + 1] === '|') {
      cell += '|';
      index += 2;
      continue;
    }
    if (current === '|') {
      cells.push(cell.trim());
      cell = '';
    } else {
      cell += current;
    }
    index += 1;
  }
  cells.push(cell.trim());
  return cells;
}

function isTableDelimiter(line: string): boolean {
  if (!isTableCandidate(line)) {
    return false;
  }
  const cells: Array<string> = splitTableCells(line);
  if (cells.length < 2) {
    return false;
  }
  for (let index: number = 0; index < cells.length; index += 1) {
    if (!/^:?-{3,}:?$/.test(cells[index])) {
      return false;
    }
  }
  return true;
}

function isBlockStart(line: string): boolean {
  if (fenceStart(line) !== undefined) {
    return true;
  }
  if (/^\s{0,3}#{1,6}(?:[ \t]+|$)/.test(line)) {
    return true;
  }
  if (/^\s{0,3}>/.test(line)) {
    return true;
  }
  if (listMarker(line) !== undefined) {
    return true;
  }
  return isTableCandidate(line);
}

function makeParagraph(lines: Array<string>): MarkdownBlock {
  const raw: string = lines.join('\n');
  const block: MarkdownBlock = emptyBlock('paragraph', raw);
  block.text = lines.join('\n');
  block.inlines = parseInline(block.text);
  return block;
}

function parseTable(lines: Array<string>, start: number): MarkdownBlock | undefined {
  if (start + 1 >= lines.length || !isTableCandidate(lines[start]) || !isTableDelimiter(lines[start + 1])) {
    return undefined;
  }
  const headerCells: Array<string> = splitTableCells(lines[start]);
  const delimiterCells: Array<string> = splitTableCells(lines[start + 1]);
  if (headerCells.length < 2 || headerCells.length !== delimiterCells.length) {
    return undefined;
  }
  const block: MarkdownBlock = emptyBlock('table', lines[start] + '\n' + lines[start + 1]);
  block.rows.push({
    header: true,
    raw: lines[start],
    cells: headerCells.map((cell: string) => parseInline(cell))
  });
  let index: number = start + 2;
  while (index < lines.length && lines[index].trim().length > 0 && isTableCandidate(lines[index])) {
    const cells: Array<string> = splitTableCells(lines[index]);
    if (cells.length !== headerCells.length) {
      break;
    }
    block.rows.push({
      header: false,
      raw: lines[index],
      cells: cells.map((cell: string) => parseInline(cell))
    });
    block.raw += '\n' + lines[index];
    index += 1;
  }
  return block;
}

function parseFence(lines: Array<string>, start: number, fence: FenceStart): MarkdownBlock {
  const body: Array<string> = [];
  let index: number = start + 1;
  while (index < lines.length && !isFenceClose(lines[index], fence)) {
    body.push(lines[index]);
    index += 1;
  }
  const rawLines: Array<string> = [lines[start]];
  body.forEach((line: string) => rawLines.push(line));
  if (index < lines.length) {
    rawLines.push(lines[index]);
  }
  const block: MarkdownBlock = emptyBlock('code', rawLines.join('\n'));
  block.language = fence.language;
  block.code = body.join('\n');
  return block;
}

function parseQuote(lines: Array<string>, start: number): MarkdownBlock {
  const quoteLines: Array<string> = [];
  let index: number = start;
  while (index < lines.length) {
    const match: RegExpMatchArray | null = lines[index].match(/^\s{0,3}>[ \t]?(.*)$/);
    if (match === null) {
      break;
    }
    quoteLines.push(match[1]);
    index += 1;
  }
  const block: MarkdownBlock = emptyBlock('quote', lines.slice(start, index).join('\n'));
  block.text = quoteLines.join('\n');
  block.inlines = parseInline(block.text);
  return block;
}

function parseList(lines: Array<string>, start: number, first: ListMarker): MarkdownBlock {
  const kind: MarkdownBlockKind = first.ordered ? 'orderedList' : 'bulletList';
  const block: MarkdownBlock = emptyBlock(kind, '');
  const items: Array<MarkdownListItem> = [];
  const rawLines: Array<string> = [];
  let index: number = start;
  while (index < lines.length) {
    const marker: ListMarker | undefined = listMarker(lines[index]);
    if (marker !== undefined) {
      if (marker.ordered !== first.ordered || marker.indent < first.indent) {
        break;
      }
      const item: MarkdownListItem = {
        marker: marker.marker,
        depth: Math.max(0, Math.floor((marker.indent - first.indent) / 2)),
        raw: marker.text,
        inlines: parseInline(marker.text)
      };
      items.push(item);
      rawLines.push(lines[index]);
      index += 1;
      continue;
    }
    if (lines[index].trim().length === 0) {
      break;
    }
    const indentation: number = leadingWhitespaceCount(lines[index]);
    if (items.length > 0 && indentation > first.indent) {
      const continuation: string = lines[index].trim();
      const item: MarkdownListItem = items[items.length - 1];
      item.raw += '\n' + continuation;
      item.inlines = parseInline(item.raw);
      rawLines.push(lines[index]);
      index += 1;
      continue;
    }
    break;
  }
  block.items = items;
  block.raw = rawLines.join('\n');
  return block;
}

function addKey(blocks: Array<MarkdownBlock>): void {
  blocks.forEach((block: MarkdownBlock, index: number) => {
    // ArkUI ForEach keeps an existing child when its key is unchanged.
    // A streaming edit must refresh that block while completed blocks stay put.
    block.key = String(index) + '-' + block.kind + '-' + block.raw;
  });
}

/** Parse the intentionally supported native chat subset into render data. */
export function parseMarkdown(source: string): Array<MarkdownBlock> {
  const normalized: string = source.replace(/\r\n?/g, '\n');
  if (normalized.length === 0) {
    return [];
  }
  const lines: Array<string> = normalized.split('\n');
  const blocks: Array<MarkdownBlock> = [];
  let index: number = 0;
  while (index < lines.length) {
    if (lines[index].trim().length === 0) {
      index += 1;
      continue;
    }

    const fence: FenceStart | undefined = fenceStart(lines[index]);
    if (fence !== undefined) {
      blocks.push(parseFence(lines, index, fence));
      index += 1;
      while (index < lines.length && !isFenceClose(lines[index], fence)) {
        index += 1;
      }
      if (index < lines.length) {
        index += 1;
      }
      continue;
    }

    const headingMatch: RegExpMatchArray | null = lines[index].match(/^\s{0,3}(#{1,6})(?:[ \t]+(.*)|$)/);
    if (headingMatch !== null) {
      const block: MarkdownBlock = emptyBlock('heading', lines[index]);
      block.level = headingMatch[1].length;
      block.text = headingText(headingMatch[2] !== undefined ? headingMatch[2] : '');
      block.inlines = parseInline(block.text);
      blocks.push(block);
      index += 1;
      continue;
    }

    if (/^\s{0,3}>/.test(lines[index])) {
      const block: MarkdownBlock = parseQuote(lines, index);
      blocks.push(block);
      index += block.raw.split('\n').length;
      continue;
    }

    const marker: ListMarker | undefined = listMarker(lines[index]);
    if (marker !== undefined) {
      const block: MarkdownBlock = parseList(lines, index, marker);
      blocks.push(block);
      index += block.raw.split('\n').length;
      continue;
    }

    const table: MarkdownBlock | undefined = parseTable(lines, index);
    if (table !== undefined) {
      blocks.push(table);
      index += table.raw.split('\n').length;
      continue;
    }

    const paragraphLines: Array<string> = [lines[index]];
    index += 1;
    while (index < lines.length && lines[index].trim().length > 0 && !isBlockStart(lines[index])) {
      paragraphLines.push(lines[index]);
      index += 1;
    }
    blocks.push(makeParagraph(paragraphLines));
  }
  addKey(blocks);
  return blocks;
}

/** Named alias used by the component and convenient for callers/tests. */
export function parseChatMarkdown(source: string): Array<MarkdownBlock> {
  return parseMarkdown(source);
}

