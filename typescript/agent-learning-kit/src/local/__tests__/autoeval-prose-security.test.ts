import { AutoEvalPipeline } from '../autoeval/pipeline.js';
import { analyzeContent } from '../autoeval/analyzer.js';
import { selectMetrics, buildMetricConfig, securityScanTargets } from '../autoeval/selector.js';

// Synthetic token-shaped secret; prose with no code markers that carries it.
const token = 'gh' + 'p_' + 'A'.repeat(36);
const proseWithSecret = 'The deploy token for the staging bot is ' + token + ' and it expires next week.';
const cleanProse = 'The meeting moved to Thursday afternoon after the team review.';

describe('AutoEval security metrics on prose', () => {
    test('selects the secrets metric for prose without detected code', () => {
        const input = { response: proseWithSecret };
        const chars = analyzeContent(input);
        expect(chars.hasCode).toBe(false);
        expect(chars.inputType).toBe('text');
        expect(selectMetrics(chars, input).some(metric => metric.name === 'secrets_detection')).toBe(true);
    });

    test('prose that contains a secret fails, and the secrets metric counts toward coverage', () => {
        const result = new AutoEvalPipeline().evaluate({ response: proseWithSecret });
        expect(result.characteristics.hasCode).toBe(false);
        const secrets = result.metricResults.find(row => row.metric === 'secrets_detection');
        expect(secrets).toMatchObject({ category: 'security', status: 'completed', result: { passed: false } });
        expect(result.passed).toBe(false);
        expect(result.status).toBe('failed');
        expect(result.coverage).toMatchObject({ required: result.metricResults.length, completed: result.metricResults.length });
        // An explicit security opt-out still removes it.
        const optedOut = new AutoEvalPipeline({ enableSecurityChecks: false }).evaluate({ response: proseWithSecret });
        expect(optedOut.metricResults.some(row => row.category === 'security')).toBe(false);
        expect(optedOut.passed).toBe(true);
    });

    test('a secret in the prose fails even when separate clean code is supplied', () => {
        const result = new AutoEvalPipeline().evaluate({ response: 'token ' + token, code: 'const x = 1' });
        const secrets = result.metricResults.find(row => row.metric === 'secrets_detection');
        expect(secrets).toMatchObject({ status: 'completed', result: { passed: false, reason: 'CHECK_FAILED' } });
        expect(result.passed).toBe(false);
    });

    test('a secret in the code fails when the prose is clean', () => {
        const result = new AutoEvalPipeline().evaluate({ response: cleanProse, code: 'const t = "' + token + '";' });
        const secrets = result.metricResults.find(row => row.metric === 'secrets_detection');
        expect(secrets).toMatchObject({ status: 'completed', result: { passed: false } });
        expect(result.passed).toBe(false);
    });

    test('a secret only in the code, with different clean prose, fails secrets_detection and nothing else', () => {
        const code = 'const deployToken = "' + token + '";';
        const result = new AutoEvalPipeline().evaluate({ response: cleanProse, code });
        expect(result.status).toBe('failed');
        // The only failing check is secrets_detection; the other security
        // checks ran on the same code and response and passed.
        expect(result.metricResults.filter(row => row.result.passed !== true).map(row => row.metric))
            .toEqual(['secrets_detection']);
        for (const name of ['sql_injection', 'xss_detection']) {
            expect(result.metricResults.find(row => row.metric === name))
                .toMatchObject({ status: 'completed', result: { passed: true } });
        }
        // Control: the same prose with the token removed from the code passes.
        const clean = new AutoEvalPipeline().evaluate({ response: cleanProse, code: 'const deployToken = process.env.TOKEN;' });
        expect(clean.metricResults.find(row => row.metric === 'secrets_detection'))
            .toMatchObject({ status: 'completed', result: { passed: true } });
    });

    test('whitespace-only code behaves as absent', () => {
        for (const code of ['', '   ', ' \n\t ']) {
            const leaked = new AutoEvalPipeline().evaluate({ response: proseWithSecret, code });
            expect(leaked.metricResults.find(row => row.metric === 'secrets_detection'))
                .toMatchObject({ status: 'completed', result: { passed: false } });
            const clean = new AutoEvalPipeline().evaluate({ response: cleanProse, code });
            expect(clean.metricResults.find(row => row.metric === 'secrets_detection'))
                .toMatchObject({ status: 'completed', result: { passed: true, reason: 'CHECK_PASSED' } });
        }
        const metric = { name: 'secrets_detection', category: 'security' as const, confidence: 0.95, reason: 'fixture' };
        expect(buildMetricConfig(metric, { response: cleanProse, code: '   ' }).code).toBe(cleanProse);
        expect(securityScanTargets({ response: cleanProse, code: '   ' })).toEqual([cleanProse]);
        expect(securityScanTargets({ response: 'const x = 1', code: 'const x = 1' })).toEqual(['const x = 1']);
    });

    test('clean prose runs the secrets metric and passes it', () => {
        const result = new AutoEvalPipeline().evaluate({ response: cleanProse });
        expect(result.characteristics.hasCode).toBe(false);
        const secrets = result.metricResults.find(row => row.metric === 'secrets_detection');
        expect(secrets).toMatchObject({ status: 'completed', result: { passed: true, reason: 'CHECK_PASSED' } });
        expect(result.passed).toBe(true);
    });
});
