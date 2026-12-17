import test from 'node:test';
import assert from 'node:assert/strict';
import { parseInline, parseMarkdown } from '../main/ets/components/ChatMarkdownParser.ts';

test('streaming revises the active ArkUI block without replacing finished blocks', () => {
  const before = parseMarkdown('已完成\n\n答');
  const after = parseMarkdown('已完成\n\n答案');
  const corrected = parseMarkdown('已完成\n\n回复');
  assert.equal(before[0].key, after[0].key);
  assert.notEqual(before[1].key, after[1].key);
  assert.notEqual(after[1].key, corrected[1].key);
});
function kinds(blocks) {
  return blocks.map((block) => block.kind);
}

test('parses the native chat subset without interpreting links or HTML', () => {
  const source = [
    '# Summary',
    '',
    'A **bold** answer with `inline` code.',
    '',
    '- first item',
    '- second item',
    '',
    '1. one',
    '2. two',
    '',
    '> quoted **line**',
    '',
    '| Metric | Value |',
    '| --- | --- |',
    '| loss | `0.2` |',
    '',
    '```python',
    '**literal**',
    '```'
  ].join('\n');

  const blocks = parseMarkdown(source);
  assert.deepEqual(kinds(blocks), ['heading', 'paragraph', 'bulletList', 'orderedList', 'quote', 'table', 'code']);
  assert.equal(blocks[0].level, 1);
  assert.equal(blocks[1].inlines[1].kind, 'bold');
  assert.equal(blocks[1].inlines[1].text, 'bold');
  assert.equal(blocks[1].inlines[3].kind, 'code');
  assert.equal(blocks[2].items.length, 2);
  assert.equal(blocks[3].items[1].marker, '2.');
  assert.equal(blocks[4].inlines[1].kind, 'bold');
  assert.equal(blocks[5].rows.length, 2);
  assert.equal(blocks[5].rows[0].header, true);
  assert.equal(blocks[6].language, 'python');
  assert.equal(blocks[6].code, '**literal**');

  const unsupported = parseInline('[docs](https://example.com) <b>literal</b>');
  assert.equal(unsupported.length, 1);
  assert.equal(unsupported[0].text, '[docs](https://example.com) <b>literal</b>');
});

test('keeps malformed and streaming partial input readable', () => {
  const partial = parseMarkdown(['```', 'still **code**', 'more'].join('\n'));
  assert.equal(partial.length, 1);
  assert.equal(partial[0].kind, 'code');
  assert.equal(partial[0].code, 'still **code**\nmore');

  const unmatched = parseInline('unclosed **bold and `code');
  assert.equal(unmatched.length, 1);
  assert.equal(unmatched[0].kind, 'text');
  assert.equal(unmatched[0].text, 'unclosed **bold and `code');

  const windowsNewlines = parseMarkdown('first\r\n\r\nsecond');
  assert.equal(windowsNewlines.length, 2);
  assert.equal(windowsNewlines[0].raw, 'first');
  assert.equal(windowsNewlines[1].raw, 'second');
});

