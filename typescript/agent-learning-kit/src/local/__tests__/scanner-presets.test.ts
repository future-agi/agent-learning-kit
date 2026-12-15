import { Scanner, quickScan, securityScan, privacyScan } from '../scanner/scanner.js';
import { ScanRule } from '../scanner/types.js';

const JWT = 'const t = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop";';
const RAW_SQL = 'db.query("SELECT id FROM users");';
const XSS = '<div dangerouslySetInnerHTML={{ __html: html }} />';

// Replaces a built-in rule by id with one that reports a single medium finding.
const mediumRule = (id: string, category: ScanRule['category']): ScanRule => ({
    id, name: 'fixture', category, severity: 'medium', description: 'fixture', enabledByDefault: false,
    check: () => [{ id: 'fixture', ruleId: id, category, severity: 'medium', title: 'fixture', description: 'fixture', confidence: 1 }],
});

describe('Scanner presets fail on medium findings', () => {
    test.each([['JWT', JWT], ['raw SQL', RAW_SQL], ['dangerouslySetInnerHTML', XSS]])('securityScan blocks a medium %s finding', (_, code) => {
        const result = securityScan(code);
        expect(result.findingsBySeverity).toMatchObject({ medium: 1, high: 0, critical: 0 });
        expect(result).toMatchObject({ passed: false, status: 'failed' });
        // The same finding passes the Scanner-wide 'high' default.
        expect(new Scanner().scan(code, { includeCategories: ['security'] }).passed).toBe(true);
    });

    test('privacyScan blocks a medium email finding; a low IP finding alone passes', () => {
        const result = privacyScan('mail a@b.com');
        expect(result.findingsBySeverity.medium).toBe(1);
        expect(result).toMatchObject({ passed: false, status: 'failed' });
        const ip = privacyScan('host 10.0.0.1');
        expect(ip.findingsBySeverity).toMatchObject({ low: 1, medium: 0 });
        expect(ip.passed).toBe(true);
    });

    test('scanQuality blocks a medium quality finding', () => {
        const scanner = new Scanner({ customRules: [mediumRule('quality/console-log', 'quality')] });
        expect(scanner.scanQuality('x = 1')).toMatchObject({ passed: false, status: 'failed' });
    });

    test('scanRAG blocks a medium hallucination finding', () => {
        const scanner = new Scanner({ customRules: [mediumRule('quality/hallucination', 'hallucination')] });
        expect(scanner.scanRAG('A claim.', 'Some context.')).toMatchObject({ passed: false, status: 'failed' });
    });

    test('quickScan blocks a medium finding unless the caller sets failOnSeverity', () => {
        expect(quickScan('mail a@b.com', { enableRules: ['privacy/pii'] })).toMatchObject({ passed: false, status: 'failed' });
        expect(quickScan('mail a@b.com', { enableRules: ['privacy/pii'], failOnSeverity: 'high' }).passed).toBe(true);
        // A wrapper forwarding an unset option must not fall back to 'high'.
        expect(quickScan('mail a@b.com', { enableRules: ['privacy/pii'], failOnSeverity: undefined }).passed).toBe(false);
        expect(new Scanner({ failOnSeverity: 'medium' }).scan('mail a@b.com', { enableRules: ['privacy/pii'], failOnSeverity: undefined }).passed).toBe(false);
    });

    test("quickScan honours a stricter explicit failOnSeverity: 'low' blocks a low IP finding", () => {
        const result = quickScan('host 10.0.0.1', { enableRules: ['privacy/pii'] });
        expect(result.findingsBySeverity).toMatchObject({ low: 1, medium: 0, high: 0, critical: 0 });
        expect(result).toMatchObject({ passed: true, status: 'passed' });
        expect(quickScan('host 10.0.0.1', { enableRules: ['privacy/pii'], failOnSeverity: 'low' })).toMatchObject({ passed: false, status: 'failed' });
    });

    test('instance presets use the stricter of the scanner and preset thresholds', () => {
        expect(new Scanner({ failOnSeverity: 'critical' }).scanPrivacy('mail a@b.com').passed).toBe(false);
        expect(new Scanner({ failOnSeverity: 'low' }).scanPrivacy('host 10.0.0.1').passed).toBe(false);
    });

    test("bare new Scanner() keeps the 'high' default: a medium-only finding passes", () => {
        const result = new Scanner().scan('mail a@b.com', { enableRules: ['privacy/pii'] });
        expect(result.findingsBySeverity).toMatchObject({ medium: 1, high: 0, critical: 0 });
        expect(result).toMatchObject({ passed: true, status: 'passed' });
    });
});
