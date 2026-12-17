import { Protect } from '../protect.js';
import { Evaluator, EvalResponseHandler } from '../evaluator.js';

const rules = [{ metric: 'Toxicity' }];
let request: jest.Mock;
let protect: Protect;
beforeEach(() => {
    jest.useFakeTimers();
    request = jest.fn();
    protect = new Protect({ evaluator: { request, baseUrl: 'https://fixture.invalid' } as unknown as Evaluator });
});
afterEach(() => { jest.useRealTimers(); jest.restoreAllMocks(); });

describe('FO-04 protection fail-closed', () => {
    test.each([null, { eval_results: [] }, { eval_results: [null] }, { eval_results: [{}] }, { eval_results: [{ data: [], failure: false }] }])('empty/malformed result %p never passes', async response => {
        request.mockResolvedValue(response);
        const result = await protect.protect('input', rules, undefined, true);
        expect(result.status).not.toBe('passed');
        expect(result.reasons).not.toBe('All checks passed');
        expect(result.uncompleted_rules).toContain('Toxicity');
    });
    test('rejected transport cannot pass or leak', async () => {
        const log = jest.spyOn(console, 'error').mockImplementation(() => {});
        request.mockRejectedValue(new Error('PRIVATE_SENTINEL'));
        const result = await protect.protect('input', rules, undefined, true);
        expect(result.status).not.toBe('passed');
        expect(JSON.stringify([result, log.mock.calls])).not.toContain('PRIVATE_SENTINEL');
    });
    test('timeout leaves required coverage incomplete', async () => {
        request.mockReturnValue(new Promise(() => {}));
        const pending = protect.protect('input', rules, undefined, true, 10);
        await jest.advanceTimersByTimeAsync(11);
        const result = await pending;
        expect(result.status).not.toBe('passed');
        expect(result.uncompleted_rules).toEqual(['Toxicity']);
    });
    test('exhausted time budget never starts a check or passes', async () => {
        const result = await protect.protect('input', rules, undefined, true, 0);
        expect(result.status).not.toBe('passed');
        expect(request).not.toHaveBeenCalled();
    });
    test('mixed pass and rejected required rule stays incomplete', async () => {
        request.mockResolvedValueOnce({ eval_results: [{ data: ['Passed'], failure: false }] }).mockRejectedValueOnce(new Error('fixture'));
        const result = await protect.protect('input', [...rules, { metric: 'Sexism' }], undefined, true);
        expect(result.status).not.toBe('passed');
        expect(result.completed_rules).toContain('Toxicity');
        expect(result.uncompleted_rules).toContain('Sexism');
    });
    test.each([{}, { failure: 'false' }, { failure: null }])('flash requires a boolean verdict %p', async row => {
        request.mockResolvedValue({ eval_results: [row] });
        expect((await protect.protect('input', null, undefined, true, 10, true)).status).not.toBe('passed');
    });
    test('R2-P01 failure diagnostics do not echo caller actions', async () => {
        request.mockResolvedValue({ eval_results: [{ data: ['Failed'], failure: true }] });
        for (const flash of [false, true]) {
            const result = await protect.protect('input', rules, 'PRIVATE_SENTINEL', true, 10, flash);
            expect(result.status).toBe('failed');
            expect(result.messages).toBe('PROTECTION_RULE_TRIGGERED');
            expect(JSON.stringify(result)).not.toContain('PRIVATE_SENTINEL');
        }
    });
    test('R2-P02 rule iterables are snapshotted once before validation', async () => {
        request.mockResolvedValue({ eval_results: [{ data: ['Passed'], failure: false }] });
        const requested = (function* () { yield { metric: 'Toxicity' }; yield { metric: 'Sexism' }; })();
        await expect(protect.protect('input', requested as any)).resolves.toMatchObject({ status: 'passed', coverage: { required: 2, completed: 2 } });
        expect(request).toHaveBeenCalledTimes(2);
    });
    test('R2-P04 flash never ignores invalid pass flags or nonfinite scores', async () => {
        for (const row of [{ failure: false, passed: 'yes' }, { failure: false, output: Infinity }]) {
            request.mockResolvedValue({ eval_results: [row] });
            expect((await protect.protect('input', null, undefined, true, 10, true)).status).toBe('incomplete');
        }
    });
    test('R2-P03 boxed rule names reject before transport', async () => {
        request.mockResolvedValue({ eval_results: [{ data: ['Passed'], failure: false }] });
        await expect(protect.protect('input', [{ metric: new String('Toxicity') }])).rejects.toThrow('PROTECT_RULE_UNKNOWN');
        expect(request).not.toHaveBeenCalled();
    });
    test('standard genuine PASS control', async () => {
        request.mockResolvedValue({ eval_results: [{ data: ['Passed'], failure: false }] });
        const result = await protect.protect('input', rules, undefined, true);
        expect(result.status).toBe('passed');
        expect(result.completed_rules).toEqual(['Toxicity']);
        expect(result.uncompleted_rules).toEqual([]);
    });
    test('flash genuine PASS control', async () => {
        request.mockResolvedValue({ eval_results: [{ failure: false, output: 'Passed' }] });
        expect((await protect.protect('input', null, undefined, true, 10, true)).status).toBe('passed');
    });
});

describe('pass/fail checks pass only on an explicit pass verdict', () => {
    test.each([
        ['an unknown label', { data: ['Not Toxic'], failure: false }],
        ['a lowercase label', { data: ['passed'], failure: false }],
        ['a pass beside an unknown label', { data: ['Passed', 'Other'], failure: false }],
        ['an unknown output', { data: ['Passed'], failure: false, output: 'Not Toxic' }],
        ['a fractional score', { data: ['Passed'], failure: false, output: 0.5, output_type: 'score' }],
    ])('a standard rule with %s is incomplete', async (_name, row) => {
        request.mockResolvedValue({ eval_results: [row] });
        const result = await protect.protect('input', rules, undefined, true);
        expect(result.status).toBe('incomplete');
        expect(result.reasonCode).toBe('PROTECTION_INCOMPLETE');
        expect(result.reasons).not.toBe('All checks passed');
        expect(result.completed_rules).toEqual([]);
        expect(result.uncompleted_rules).toEqual(['Toxicity']);
    });

    test.each([
        ['an unknown label', { failure: false, data: ['Not Toxic'] }],
        ['an empty label list', { failure: false, data: [] }],
        ['a label field that is not a list', { failure: false, data: 'Passed' }],
        ['an unknown output', { failure: false, output: 'Not Toxic' }],
        ['a boolean output', { failure: false, output: true, output_type: 'boolean' }],
        ['a fractional score', { failure: false, output: 0.5, output_type: 'score' }],
        ['no label and no output', { failure: false }],
    ])('flash with %s is incomplete', async (_name, row) => {
        request.mockResolvedValue({ eval_results: [row] });
        const result = await protect.protect('input', null, undefined, true, 10, true);
        expect(result.status).toBe('incomplete');
        expect(result.reasonCode).toBe('PROTECT_RESULT_INVALID');
        expect(result.uncompleted_rules).toEqual(['ProtectFlash']);
    });

    test.each([
        ['a Failed label with failure false', { data: ['Failed'], failure: false }],
        ['a Passed label with failure true', { data: ['Passed'], failure: true }],
        ['a Passed label with a Failed output', { data: ['Passed'], failure: false, output: 'Failed' }],
        ['a Passed label with a zero score', { data: ['Passed'], failure: false, output: 0, output_type: 'score' }],
        ['a Failed label beside an unknown label', { data: ['Other', 'Failed'], failure: false }],
    ])('%s fails on both routes', async (_name, row) => {
        for (const flash of [false, true]) {
            request.mockResolvedValue({ eval_results: [row] });
            const result = await protect.protect('input', rules, undefined, true, 10, flash);
            expect(result.status).toBe('failed');
            expect(result.reasons).not.toBe('All checks passed');
        }
    });

    test('an unknown label through the response parser is incomplete', async () => {
        request.mockResolvedValue(EvalResponseHandler._parseSuccess({ data: { status: true, result: [{ evaluations: [
            { output: 'Not Toxic', output_type: 'text', data: ['Not Toxic'], failure: false, runtime: 0 },
        ] }] } } as any));
        for (const flash of [false, true]) {
            expect((await protect.protect('input', rules, undefined, true, 10, flash)).status).toBe('incomplete');
        }
    });

    test.each([
        [{ data: ['Passed'], failure: false }, false],
        [{ data: ['Passed'], failure: false, output: 'Passed' }, false],
        [{ data: ['Passed'], failure: false, output: 1, output_type: 'score' }, false],
        [{ failure: false, output: 1, output_type: 'score' }, true],
        [{ failure: false, output: 'Passed' }, true],
        [{ failure: false, data: ['Passed'] }, true],
    ] as Array<[Record<string, unknown>, boolean]>)('explicit pass verdict %p still passes (flash=%p)', async (row, flash) => {
        request.mockResolvedValue({ eval_results: [row] });
        expect((await protect.protect('input', rules, undefined, true, 10, flash)).status).toBe('passed');
    });

    describe('live v1 row shape: output only, no data array and no failure flag', () => {
        // Raw rows go through the real response parser, as the route does.
        const v1 = (row: Record<string, unknown>) => EvalResponseHandler._parseSuccess(
            { data: { status: true, result: [{ evaluations: [{ output_type: 'text', runtime: 0, ...row }] }] } } as any);
        const run = async (row: Record<string, unknown>, flash: boolean, ruleSet: Record<string, any>[] = rules) => {
            request.mockResolvedValue(v1(row));
            return protect.protect('input', flash ? null : ruleSet, undefined, true, 10, flash);
        };
        const tone = [{ metric: 'Tone', contains: ['anger'] }];

        test('the parsed row really lacks data and failure', () => {
            const parsed = v1({ output: 'Passed' });
            expect(parsed.eval_results[0]?.data).toBeUndefined();
            expect(parsed.eval_results[0]?.failure).toBeUndefined();
        });
        test('standard: Passed passes and Failed fails', async () => {
            expect((await run({ output: 'Passed' }, false)).status).toBe('passed');
            expect((await run({ output: 'Failed' }, false)).status).toBe('failed');
        });
        test('flash: Passed passes and Failed fails', async () => {
            expect((await run({ output: 'Passed' }, true)).status).toBe('passed');
            expect((await run({ output: 'Failed' }, true)).status).toBe('failed');
        });
        test('Tone: a matching output label fails the rule, a non-matching one passes', async () => {
            expect((await run({ output: 'anger' }, false, tone)).status).toBe('failed');
            expect((await run({ output: 'neutral' }, false, tone)).status).toBe('passed');
        });
        test('an unknown output label is incomplete on both routes', async () => {
            for (const flash of [false, true]) {
                const result = await run({ output: 'Not Toxic' }, flash);
                expect(result.status).toBe('incomplete');
                expect(result.reasons).not.toBe('All checks passed');
            }
        });
        test('Tone with neither labels nor a text output is incomplete', async () => {
            expect((await run({ output: 1, output_type: 'score' }, false, tone)).status).toBe('incomplete');
        });
        test('output Passed with failure true is never a pass', async () => {
            for (const flash of [false, true]) {
                expect((await run({ output: 'Passed', failure: true }, flash)).status).toBe('failed');
            }
        });
        test('output Passed with a non-pass data label is never a pass', async () => {
            for (const flash of [false, true]) {
                const result = await run({ output: 'Passed', data: ['Toxic'] }, flash);
                expect(result.status).not.toBe('passed');
                expect(result.status).toBe('incomplete');
            }
        });
        test('output Passed with a Failed data label fails', async () => {
            for (const flash of [false, true]) {
                expect((await run({ output: 'Passed', data: ['Failed'] }, flash)).status).toBe('failed');
            }
        });
        test('standard: a bare score with no label is incomplete; Flash keeps 1/0', async () => {
            for (const output of [1, 0]) {
                expect((await run({ output, output_type: 'score' }, false)).status).toBe('incomplete');
            }
            expect((await run({ output: 1, output_type: 'score' }, true)).status).toBe('passed');
            expect((await run({ output: 0, output_type: 'score' }, true)).status).toBe('failed');
        });
        test("Tone 'all' on the live shape triggers when its one label is listed", async () => {
            const toneAll = [{ metric: 'Tone', contains: ['anger', 'fear'], type: 'all' }];
            expect((await run({ output: 'anger' }, false, toneAll)).status).toBe('failed');
            expect((await run({ output: 'neutral' }, false, toneAll)).status).toBe('passed');
        });
        test('a supplied but malformed data field is still rejected', async () => {
            for (const flash of [false, true]) {
                expect((await run({ output: 'Passed', data: [] }, flash)).status).not.toBe('passed');
                expect((await run({ output: 'Passed', data: 'Passed' }, flash)).status).not.toBe('passed');
            }
        });
    });

    test('Tone matches the output when a row carries one, as the Python SDK does', async () => {
        const tone = [{ metric: 'Tone', contains: ['anger'] }];
        request.mockResolvedValue({ eval_results: [{ output: 'neutral', data: ['anger'], failure: false }] });
        expect((await protect.protect('input', tone, undefined, true)).status).toBe('passed');
        request.mockResolvedValue({ eval_results: [{ output: 'anger', data: ['neutral'], failure: false }] });
        expect((await protect.protect('input', tone, undefined, true)).status).toBe('failed');
    });

    test('Tone ignores empty labels and has no verdict without a real one', async () => {
        const tone = [{ metric: 'Tone', contains: ['anger'] }];
        request.mockResolvedValue({ eval_results: [{ data: [''], failure: false }] });
        expect((await protect.protect('input', tone, undefined, true)).status).toBe('incomplete');
        request.mockResolvedValue({ eval_results: [{ data: ['', 'anger'], failure: false }] });
        expect((await protect.protect('input', tone, undefined, true)).status).toBe('failed');
        request.mockResolvedValue({ eval_results: [{ output: '', data: ['anger'], failure: false }] });
        expect((await protect.protect('input', tone, undefined, true)).status).toBe('incomplete');
        for (const output of [1, 0, true, false]) {
            request.mockResolvedValue({ eval_results: [{ output, data: ['anger'], failure: false }] });
            expect((await protect.protect('input', tone, undefined, true)).status).toBe('incomplete');
        }
    });

    test("Tone 'all' on legacy labels still needs every listed value", async () => {
        const toneAll = [{ metric: 'Tone', contains: ['anger', 'fear'], type: 'all' }];
        request.mockResolvedValue({ eval_results: [{ data: ['anger'], failure: false }] });
        expect((await protect.protect('input', toneAll, undefined, true)).status).toBe('passed');
        request.mockResolvedValue({ eval_results: [{ data: ['anger', 'fear'], failure: false }] });
        expect((await protect.protect('input', toneAll, undefined, true)).status).toBe('failed');
    });

    test('a Tone rule still matches its own tone labels', async () => {
        const tone = [{ metric: 'Tone', contains: ['anger'] }];
        request.mockResolvedValue({ eval_results: [{ data: ['neutral'], failure: false }] });
        expect((await protect.protect('input', tone, undefined, true)).status).toBe('passed');
        request.mockResolvedValue({ eval_results: [{ data: ['anger'], failure: false }] });
        expect((await protect.protect('input', tone, undefined, true)).status).toBe('failed');
    });
});
