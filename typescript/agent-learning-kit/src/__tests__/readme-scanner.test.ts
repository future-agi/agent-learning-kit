import fs from 'node:fs';
import path from 'node:path';
import ts from 'typescript';
import * as local from '../local/index.js';

const readme = fs.readFileSync(path.resolve(__dirname, '../../README.md'), 'utf8');
const section = readme.split('### Scanner pass/fail threshold\n')[1].split('\n### ')[0];

describe('README scanner section', () => {
  test('a default scan without source material is incomplete, as the section says', () => {
    for (const result of [new local.Scanner().scan('Nothing to see here.'), local.quickScan('Nothing to see here.')]) {
      expect(result).toMatchObject({ status: 'incomplete', passed: false, findings: [] });
    }
    expect(section).not.toMatch(/`new Scanner\(\)\.scan\(\.\.\.\)`\s+passes/);
    expect(section).toContain('`incomplete`');
    expect(section).toContain('`context.ragContext`');
  });

  test('the example passes with one medium finding', () => {
    const example = /```typescript\n([\s\S]*?)```/.exec(section)?.[1] ?? '';
    const { outputText } = ts.transpileModule(example, { compilerOptions: { module: ts.ModuleKind.CommonJS } });
    const printed: unknown[][] = [];
    new Function('require', 'exports', 'console', outputText)(
      (name: string) => (name === '@future-agi/agent-learning-kit/local' ? local : undefined),
      {},
      { log: (...values: unknown[]) => printed.push(values) },
    );
    expect(printed).toEqual([[true, 1]]);
    expect(example).toContain('// true 1');
  });
});
