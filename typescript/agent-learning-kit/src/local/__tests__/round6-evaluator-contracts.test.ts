/**
 * ALK-R6-EVALUATOR: fixed diagnostics and captured cloud conversion contracts.
 * Authored only; execution belongs to the parent's admitted test venue.
 */
import { HybridEvaluator, LocalEvaluator } from '../evaluator';
import type { Evaluator } from '../../evaluator';
import * as metrics from '../metrics/index';

function cloudFixture() {
    const cloudResult = { eval_results: [{ name: 'coherence', output: 1, runtime: 0 }] };
    const evaluate = jest.fn().mockResolvedValue(cloudResult);
    const hybrid = new HybridEvaluator({ cloudEvaluator: { evaluate } as unknown as Evaluator });
    return { cloudResult, evaluate, hybrid };
}

describe('Round 6 evaluator contracts', () => {
    it('R6-EC01 throws exactly the fixed code for a private multiline unknown metric name', () => {
        const evaluator = new LocalEvaluator({ strictMode: true });
        const metric = 'SYNTHETIC_PRIVATE_METRIC_TEXT\nFORGED_DIAGNOSTIC';
        let thrown: unknown;
        try {
            evaluator.evaluate(metric, [{ response: 'text' }]);
        } catch (error) {
            thrown = error;
        }
        expect(thrown).toBeInstanceOf(Error);
        expect((thrown as Error).message).toBe('METRIC_NOT_LOCAL');
        expect(new LocalEvaluator().evaluate(metric, [{ response: 'text' }]).errors)
            .toEqual([{ metric, error: 'METRIC_NOT_LOCAL' }]);
    });

    it('R6-EC08 keeps a hostile metric name out of the whole error object and console/stderr', () => {
        const evaluator = new LocalEvaluator({ strictMode: true });
        const metric = 'SYNTHETIC_HOSTILE_METRIC_NAME\nFORGED_LINE';
        const spies = ['error', 'warn', 'log', 'info', 'debug'].map(level =>
            jest.spyOn(console, level as 'error').mockImplementation(() => undefined));
        const stderr = jest.spyOn(process.stderr, 'write').mockImplementation(() => true);
        let thrown: unknown;
        let observed = '';
        try {
            evaluator.evaluate(metric, [{ response: 'text' }]);
        } catch (error) {
            thrown = error;
        } finally {
            // Read the call histories before mockRestore clears them.
            observed = JSON.stringify([...spies, stderr].map(spy => spy.mock.calls));
            spies.forEach(spy => spy.mockRestore());
            stderr.mockRestore();
        }
        expect(thrown).toBeInstanceOf(Error);
        const error = thrown as Error & { cause?: unknown };
        expect(error.message).toBe('METRIC_NOT_LOCAL');
        expect(error.cause).toBeUndefined();
        for (const key of Object.getOwnPropertyNames(error)) {
            expect(String((error as unknown as Record<string, unknown>)[key])).not.toContain('SYNTHETIC_HOSTILE_METRIC_NAME');
        }
        expect(String(error)).not.toContain('SYNTHETIC_HOSTILE_METRIC_NAME');
        expect(observed).not.toContain('SYNTHETIC_HOSTILE_METRIC_NAME');
    });

    it('R6-EC02 sends a primitive response and an ordinary record-valued additional field to cloud', async () => {
        const { cloudResult, evaluate, hybrid } = cloudFixture();
        const result = await hybrid.evaluate('coherence', [{
            response: 'valid text', metadata: { source: 'fixture' }
        }]);
        expect(evaluate).toHaveBeenCalledTimes(1);
        expect(evaluate).toHaveBeenCalledWith('coherence', {
            response: ['valid text'], metadata: ['[object Object]']
        }, { modelName: 'gpt-4o' });
        // A cloud result without a status gains the verdict derived from its rows.
        expect(result.results).toMatchObject({ ...cloudResult, status: 'completed', reasonCode: 'EVALUATION_COMPLETED' });
        expect(result.errors).toEqual([]);
        expect(result.executedLocally).toEqual([]);
        expect(result.executedCloud).toEqual(['coherence']);
    });

    it('R6-EC03 preserves ordinary nested-array and primitive cloud field conversion', async () => {
        const { evaluate, hybrid } = cloudFixture();
        const result = await hybrid.evaluate('coherence', [{
            response: 'valid text',
            tags: ['start', [{ source: 'fixture' }, null, 2], undefined, false],
            empty: [],
            nestedEmpty: [[], {}],
            absent: undefined,
            nil: null,
            count: 0,
            enabled: false
        }]);
        expect(evaluate).toHaveBeenCalledTimes(1);
        expect(evaluate).toHaveBeenCalledWith('coherence', {
            response: ['valid text'],
            tags: ['start,[object Object],,2,,false'],
            empty: [''],
            nestedEmpty: [',[object Object]'],
            absent: ['undefined'],
            nil: ['null'],
            count: ['0'],
            enabled: ['false']
        }, { modelName: 'gpt-4o' });
        expect(result.errors).toEqual([]);
    });

    it('R6-EC04 converts only the first captured field and nested element values', async () => {
        const { evaluate, hybrid } = cloudFixture();
        let responseReads = 0;
        let metadataReads = 0;
        let sourceReads = 0;
        let tagsReads = 0;
        let elementReads = 0;
        const metadata = { get source() { sourceReads++; return 'fixture'; } };
        const nested = ['placeholder'];
        Object.defineProperty(nested, '0', {
            enumerable: true,
            get() { return ++elementReads === 1 ? 'first element' : 'later element'; }
        });
        const tags = [metadata, nested];
        const input = {
            get response() { return ++responseReads === 1 ? 'first response' : 'later response'; },
            get metadata() { metadataReads++; return metadata; },
            get tags() { tagsReads++; return tags; }
        };
        const result = await hybrid.evaluate('coherence', [input]);
        expect(responseReads).toBe(1);
        expect(metadataReads).toBe(1);
        expect(sourceReads).toBe(1);
        expect(tagsReads).toBe(1);
        expect(elementReads).toBe(1);
        expect(evaluate).toHaveBeenCalledTimes(1);
        expect(evaluate).toHaveBeenCalledWith('coherence', {
            response: ['first response'],
            metadata: ['[object Object]'],
            tags: ['[object Object],first element']
        }, { modelName: 'gpt-4o' });
        expect(result.errors).toEqual([]);
    });

    it('R6-EC05 keeps local metrics and genuinely omitted configs working', async () => {
        for (const evaluator of [new LocalEvaluator(), new HybridEvaluator({ offlineMode: true })]) {
            const contains = await evaluator.evaluate('contains', [{ response: 'Hello world' }], { keyword: 'world' });
            expect(contains.errors).toEqual([]);
            expect(contains.results.eval_results[0]?.output).toBe(1);
            expect(contains.executedLocally).toEqual(['contains']);
            expect(contains.executedCloud).toEqual([]);
            const json = await evaluator.evaluate('is_json', [{ response: '{"valid":true}' }]);
            expect(json.errors).toEqual([]);
            expect(json.results.eval_results[0]?.output).toBe(1);
            expect(json.executedLocally).toEqual(['is_json']);
            expect(json.executedCloud).toEqual([]);
        }
    });

    it('R6-EC06 keeps a genuine metric throw distinct from a zero-score diagnostic result', () => {
        let messageReads = 0;
        const thrown = { get message() { messageReads++; return 'SYNTHETIC_METRIC_ERROR_TEXT'; } };
        const runMetric = jest.spyOn(metrics, 'runMetric').mockImplementationOnce(() => { throw thrown; });
        try {
            const result = new LocalEvaluator().evaluate('contains', [{ response: 'text' }], { keyword: 'text' });
            expect(runMetric).toHaveBeenCalledTimes(1);
            expect(runMetric).toHaveBeenCalledWith('contains', 'text', { keyword: 'text', response: 'text' });
            expect(result).toEqual({
                results: { eval_results: [{
                    name: 'contains', output: null, reason: 'METRIC_EXECUTION_FAILED', runtime: 0, failure: true
                }], status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE' },
                executedLocally: ['contains'],
                executedCloud: [],
                errors: [{ metric: 'contains', error: 'METRIC_EXECUTION_FAILED' }]
            });
            expect(messageReads).toBe(0);
        } finally {
            runMetric.mockRestore();
        }
    });

    it('R6-EC07 retains the invalid-regex zero/false leaf result and reports it as an error in the wrapper', () => {
        expect(metrics.runMetric('regex', 'test', { pattern: '[invalid' })).toEqual({
            score: 0, passed: false, reason: 'METRIC_CONFIG_INVALID'
        });
        const result = new LocalEvaluator().evaluate('regex', [{ response: 'test' }], { pattern: '[invalid' });
        expect(result).toEqual({
            results: { eval_results: [{
                name: 'regex', output: null, reason: 'METRIC_CONFIG_INVALID', runtime: 0, failure: true
            }], status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE' },
            executedLocally: ['regex'],
            executedCloud: [],
            errors: [{ metric: 'regex', error: 'METRIC_CONFIG_INVALID' }]
        });
    });

    it.each(['NO_EVIDENCE', 'METRIC_CONFIG_INVALID', 'INVALID_SECURITY_PATTERN', 'SCHEMA_MISSING', 'SCHEMA_UNSUPPORTED'])(
        'R6-EC09 reports a %s local metric diagnostic like a judge diagnostic', code => {
            const runMetric = jest.spyOn(metrics, 'runMetric').mockReturnValueOnce({ score: 0, passed: false, reason: code });
            try {
                const result = new LocalEvaluator().evaluate('contains', [{ response: 'text' }], { keyword: 'text' });
                expect(result.errors).toEqual([{ metric: 'contains', error: code }]);
                expect(result.results.eval_results).toEqual([{ name: 'contains', output: null, reason: code, runtime: 0, failure: true }]);
                expect(result.results).toMatchObject({ status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE' });
            } finally {
                runMetric.mockRestore();
            }
        });

    it('R6-EC10 keeps a batch incomplete when a sub-evaluation has no rows', () => {
        const result = new LocalEvaluator().evaluateBatch([
            { metricName: 'contains', inputs: [{ response: 'Hello world' }], config: { keyword: 'world' } },
            { metricName: 'contains', inputs: [], config: { keyword: 'world' } }
        ]);
        expect(result.errors).toEqual([]);
        expect(result.results).toMatchObject({ status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE' });
    });

    it('R6-EC11 reports a non-object cloud result as incomplete', async () => {
        for (const value of [undefined, null, 'text', 1, []]) {
            const evaluate = jest.fn().mockResolvedValue(value);
            const hybrid = new HybridEvaluator({ cloudEvaluator: { evaluate } as unknown as Evaluator });
            const result = await hybrid.evaluate('coherence', [{ response: 'text' }]);
            expect(result.errors).toEqual([{ metric: 'coherence', error: 'EVALUATION_INCOMPLETE' }]);
            expect(result.results).toMatchObject({ eval_results: [], status: 'incomplete' });
        }
    });

    it('R6-EC12 derives a missing cloud status from the rows', async () => {
        const cases: Array<[Record<string, unknown>, unknown[]]> = [
            [{ eval_results: [{ name: 'coherence', output: 0.2, failure: true, runtime: 0 }] }, []],
            [{ eval_results: [{ name: 'coherence', output: null, failure: true, runtime: 0 }] }, [{ metric: 'coherence', error: 'EVALUATION_INCOMPLETE' }]],
            [{ eval_results: [] }, [{ metric: 'coherence', error: 'EVALUATION_INCOMPLETE' }]],
            [{}, [{ metric: 'coherence', error: 'EVALUATION_INCOMPLETE' }]]
        ];
        for (const [cloudResult, errors] of cases) {
            const evaluate = jest.fn().mockResolvedValue(cloudResult);
            const hybrid = new HybridEvaluator({ cloudEvaluator: { evaluate } as unknown as Evaluator });
            const result = await hybrid.evaluate('coherence', [{ response: 'text' }]);
            expect(result.errors).toEqual(errors);
            // The derived verdict is also set on the returned result.
            expect(result.results).toMatchObject(errors.length === 0
                ? { status: 'failed', reasonCode: 'EVALUATION_FAILED' }
                : { status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE' });
        }
    });
});
