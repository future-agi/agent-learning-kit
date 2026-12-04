/**
 * LocalEvaluator and HybridEvaluator carry each row's verdict and report
 * judge errors and incomplete cloud results, matching the cloud result shape.
 */
import { HybridEvaluator, LocalEvaluator } from '../evaluator';
import type { LocalEvaluationResult } from '../evaluator';
import type { Evaluator } from '../../evaluator';
import type { OllamaLLM } from '../llm';

// One high-severity API key finding: score 0.4 with passed=false.
const keyedCode = 'const apiKey = "' + 'A1b2C3d4E5f6' + 'G7h8I9j0K1' + '"';

function judgeHybrid(result: Record<string, unknown>) {
    const judge = jest.fn().mockResolvedValue(result);
    return new HybridEvaluator({ localLLM: { judge } as unknown as OllamaLLM, offlineMode: true });
}

function cloudHybrid(result: Record<string, unknown>) {
    const evaluate = jest.fn().mockResolvedValue(result);
    return new HybridEvaluator({ cloudEvaluator: { evaluate } as unknown as Evaluator });
}

type Run = () => LocalEvaluationResult | Promise<LocalEvaluationResult>;
const keyedRoutes: Array<[string, Run]> = [
    ['LocalEvaluator', () => new LocalEvaluator().evaluate('secrets_detection', [{ response: keyedCode, code: keyedCode }])],
    ['HybridEvaluator heuristic route', () =>
        new HybridEvaluator({ offlineMode: true }).evaluate('secrets_detection', [{ response: keyedCode, code: keyedCode }])]
];

describe('local evaluator verdict', () => {
    it.each(keyedRoutes)('%s keeps a failing security verdict that has a nonzero score', async (_name, run) => {
        const result = await run();
        expect(result.errors).toEqual([]);
        expect(result.results.eval_results[0]?.output).toBeCloseTo(0.4);
        expect(result.results.eval_results[0]?.failure).toBe(true);
        expect(result.results.status).toBe('failed');
        expect(result.results.reasonCode).toBe('EVALUATION_FAILED');
    });

    it('marks a passing row and a completed batch', () => {
        const result = new LocalEvaluator().evaluate('contains', [{ response: 'Hello world' }], { keyword: 'world' });
        expect(result.results.eval_results[0]).toMatchObject({ output: 1, failure: false });
        expect(result.results.status).toBe('completed');
    });

    it('fails a batch when any row fails and marks it incomplete when a metric cannot run', () => {
        const evaluator = new LocalEvaluator();
        const mixed = evaluator.evaluateBatch([
            { metricName: 'contains', inputs: [{ response: 'Hello world' }], config: { keyword: 'world' } },
            { metricName: 'contains', inputs: [{ response: 'Hello there' }], config: { keyword: 'world' } }
        ]);
        expect(mixed.results.eval_results.map(row => row?.failure)).toEqual([false, true]);
        expect(mixed.results.status).toBe('failed');
        const partial = evaluator.evaluateBatch([
            { metricName: 'contains', inputs: [{ response: 'Hello world' }], config: { keyword: 'world' } },
            { metricName: 'coherence', inputs: [{ response: 'text' }] }
        ]);
        expect(partial.errors).toEqual([{ metric: 'coherence', error: 'METRIC_NOT_LOCAL' }]);
        expect(partial.results.status).toBe('incomplete');
    });
});

describe('local judge verdict', () => {
    it('keeps a failing judge verdict', async () => {
        const result = await judgeHybrid({ score: 0.4, passed: false, reason: 'JUDGE_FAILED' })
            .evaluate('coherence', [{ query: 'q', response: 'r' }]);
        expect(result.errors).toEqual([]);
        expect(result.results.eval_results[0]).toMatchObject({ output: 0.4, failure: true });
        expect(result.results.status).toBe('failed');
    });

    it('keeps a passing judge verdict', async () => {
        const result = await judgeHybrid({ score: 0.9, passed: true, reason: 'JUDGE_PASSED' })
            .evaluate('coherence', [{ query: 'q', response: 'r' }]);
        expect(result.errors).toEqual([]);
        expect(result.results.eval_results[0]).toMatchObject({ output: 0.9, failure: false });
        expect(result.results.status).toBe('completed');
    });

    it.each(['JUDGE_INPUT_INVALID', 'JUDGE_REQUEST_FAILED', 'JUDGE_RESULT_INVALID', 'NO_EVIDENCE'])(
        'reports a %s judge result as an error, not a zero score', async code => {
            const result = await judgeHybrid({ score: 0, passed: false, reason: code })
                .evaluate('coherence', [{ query: 'q', response: 'r' }]);
            expect(result.errors).toEqual([{ metric: 'coherence', error: code }]);
            expect(result.results.eval_results[0]).toMatchObject({ output: null, failure: true });
            expect(result.results.status).toBe('incomplete');
        });
});

describe('cloud result verdict', () => {
    it('reports an incomplete cloud result as an error, but not a completed failing one', async () => {
        const incomplete = {
            eval_results: [{ name: 'coherence', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0 }],
            status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE'
        };
        const result = await cloudHybrid(incomplete).evaluate('coherence', [{ response: 'text' }]);
        expect(result.errors).toEqual([{ metric: 'coherence', error: 'EVALUATION_INCOMPLETE' }]);
        expect(result.results).toBe(incomplete);
        const failed = {
            eval_results: [{ name: 'coherence', output: 0.2, failure: true, reason: 'EVALUATION_FAILED', runtime: 0 }],
            status: 'failed', reasonCode: 'EVALUATION_FAILED'
        };
        const verdict = await cloudHybrid(failed).evaluate('coherence', [{ response: 'text' }]);
        expect(verdict.errors).toEqual([]);
        expect(verdict.results.status).toBe('failed');
    });
});
