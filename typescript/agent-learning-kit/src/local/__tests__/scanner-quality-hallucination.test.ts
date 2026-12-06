import { Scanner } from '../scanner/scanner.js';
import { ScanConfig, ScanRule } from '../scanner/types.js';

// A rule that reports a single medium finding in its own category.
const mediumRule = (id: string, category: ScanRule['category']): ScanRule => ({
    id, name: 'fixture', category, severity: 'medium', description: 'fixture', enabledByDefault: false,
    check: () => [{ id: 'fixture', ruleId: id, category, severity: 'medium', title: 'fixture', description: 'fixture', confidence: 1 }],
});
const cleanRule = (id: string): ScanRule => ({
    id, name: 'fixture', category: 'custom', severity: 'high', description: 'fixture', enabledByDefault: false,
    check: () => [],
});

describe('scanQuality hallucination check', () => {
    test('runs the hallucination rule when RAG context is supplied', () => {
        const scanner = new Scanner();
        const result = scanner.scanQuality('Python was created by aliens in 3000 BC.', {
            ragContext: 'Python is a programming language created by Guido van Rossum in 1991.',
            query: 'When was Python created?'
        });
        expect(result.rulesExecuted).toContain('quality/hallucination');
    });

    test('a hallucination finding with RAG context blocks; without RAG context the rule is not requested', () => {
        const scanner = new Scanner({ customRules: [mediumRule('quality/hallucination', 'hallucination')] });
        const withRag = scanner.scanQuality('A claim.', { ragContext: 'Some context.' });
        expect(withRag).toMatchObject({ passed: false, status: 'failed' });
        expect(withRag.findingsByCategory).toMatchObject({ hallucination: 1 });
        const withoutRag = scanner.scanQuality('A claim.');
        expect(withoutRag).toMatchObject({ passed: true, status: 'passed', ruleErrors: [] });
        expect(withoutRag.rulesExecuted).not.toContain('quality/hallucination');
    });
});

const filters: Array<[string, ScanConfig]> = [
    ['a category filter', { includeCategories: ['custom'] }],
    ['a disable list', { disableRules: ['privacy/pii'] }],
];
const constructorFilters: Array<[string, ScanConfig]> = [
    ...filters,
    ['an exclude filter', { excludeCategories: ['privacy'] }],
];

describe('scan reports rules removed by a filter', () => {
    test.each(filters)('a rule requested by id but removed by %s makes the scan incomplete', (_label, filter) => {
        const scanner = new Scanner({ customRules: [cleanRule('ok')] });
        const result = scanner.scan('safe content', { enableRules: ['ok', 'privacy/pii'], ...filter });
        expect(result.rulesExecuted).toEqual(['ok']);
        // ruleIndex is the rule's position in the requesting enableRules list.
        expect(result.ruleErrors).toEqual([{ ruleIndex: 1, reasonCode: 'RULE_FILTERED' }]);
        expect(result).toMatchObject({ passed: false, status: 'incomplete', reasonCode: 'SCAN_INCOMPLETE' });
        expect(result.coverage).toMatchObject({ required: 2, completed: 1, skipped: 1 });
    });

    test('a constructor request removed by a constructor filter is reported', () => {
        const scanner = new Scanner({ customRules: [cleanRule('ok')], enableRules: ['ok', 'privacy/pii'], includeCategories: ['custom'] });
        const result = scanner.scan('safe content');
        expect(result.ruleErrors).toEqual([{ ruleIndex: 1, reasonCode: 'RULE_FILTERED' }]);
        expect(result.status).toBe('incomplete');
    });

    test('a preset on a scanner built with enableRules is not reported as filtered', () => {
        const scanner = new Scanner({ enableRules: ['security/hardcoded-secrets', 'privacy/pii'] });
        const security = scanner.scanSecurity('safe content');
        expect(security.rulesExecuted).toEqual(['security/hardcoded-secrets']);
        expect(security).toMatchObject({ passed: true, status: 'passed', ruleErrors: [] });
        const privacy = scanner.scanPrivacy('safe content');
        expect(privacy.rulesExecuted).toEqual(['privacy/pii']);
        expect(privacy).toMatchObject({ passed: true, status: 'passed', ruleErrors: [] });
    });

    test.each(constructorFilters)(
        'a per-call request by id removed by %s in the constructor is reported', (_label, filter) => {
            const scanner = new Scanner({ customRules: [cleanRule('ok')], ...filter });
            const result = scanner.scan('safe content', { enableRules: ['ok', 'privacy/pii'] });
            expect(result.rulesExecuted).toEqual(['ok']);
            expect(result.ruleErrors).toEqual([{ ruleIndex: 1, reasonCode: 'RULE_FILTERED' }]);
            expect(result).toMatchObject({ passed: false, status: 'incomplete', reasonCode: 'SCAN_INCOMPLETE' });
            expect(result.coverage).toMatchObject({ required: 2, completed: 1, skipped: 1 });
        });

    test('a per-call filter that replaces the constructor filter lets the per-call request run', () => {
        const scanner = new Scanner({ customRules: [cleanRule('ok')], includeCategories: ['custom'] });
        const result = scanner.scan('safe content', { enableRules: ['ok', 'privacy/pii'], includeCategories: ['custom', 'privacy'] });
        expect(result.rulesExecuted).toEqual(['ok', 'privacy/pii']);
        expect(result).toMatchObject({ passed: true, status: 'passed', ruleErrors: [] });
    });
});
