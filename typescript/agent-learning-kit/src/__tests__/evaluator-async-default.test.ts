import { Evaluator } from '../evaluator';
import { HttpMethod, ResponseHandler } from '../core';

import axios from 'axios';
import { __clearRegistryCache, loadRegistry } from '../core/cloudRegistry.js';

jest.mock('axios');
const previousRegistrySwitch = process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
beforeAll(() => { delete process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY; });
afterAll(() => {
    if (previousRegistrySwitch === undefined) delete process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
    else process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY = previousRegistrySwitch;
});

// Same APIKeyAuth stand-in as evaluator.test.ts: spy on 'request'.
jest.mock('../core', () => {
    const originalModule = jest.requireActual('../core');
    return {
        ...originalModule,
        APIKeyAuth: class {
            baseUrl = 'https://api.futureagi.com';
            _defaultTimeout = 200;
            request = jest.fn();
            constructor(options?: any) {}
        },
    };
});

const EVAL_URL = 'https://api.futureagi.com/sdk/api/v1/new-eval/';
const DEADLINE_MS = 600_000;
const batchInputs = { query: ['q1', 'q2'], response: ['r1', 'r2'] };

type Reply = { status: number; data: any } | Error;

const ack = (ids: string[]) => ({
    status: true,
    result: [{ evaluations: ids.map(id => ({ name: 'factual_accuracy', output_type: 'score', eval_id: id })) }],
});
const pending: Reply = { status: 200, data: { status: true, result: { eval_status: 'pending', result: 'Evaluation is being processed.' } } };
const processing: Reply = { status: 200, data: { status: true, result: { eval_status: 'processing', result: 'Evaluation is being processed.' } } };
const completed = (id: string, value: number): Reply => ({ status: 200, data: { status: true, result: {
    eval_status: 'completed',
    result: { eval_id: id, name: 'factual_accuracy', input_data: {}, reason: 'BACKEND_REASON_TEXT', runtime: 1.5,
        model: 'turing_flash', output_type: 'score', value, error_localizer_enabled: false },
} } });
const failed = (id: string, value: number | null): Reply => ({ status: 200, data: { status: true, result: {
    eval_status: 'failed',
    result: { eval_id: id, name: 'factual_accuracy', input_data: {}, reason: 'BACKEND_REASON_TEXT', runtime: 0,
        model: 'turing_flash', output_type: 'score', value, error_localizer_enabled: false,
        error_message: 'BACKEND_DENIAL_TEXT', denial: { code: 'BACKEND_DENIAL_CODE' } },
} } });

describe('Evaluator.evaluate with isAsync omitted', () => {
    let evaluator: Evaluator;
    let mockRequest: jest.Mock;
    let now: number;
    let sleeps: number[];
    let getCalls: { id: string; timeout: number; at: number }[];

    // Routes the spied transport like the real client: POST returns the raw
    // response (no handler), GETs go through the handler the evaluator passes.
    const route = (post: any, gets: Record<string, Reply[]>, getCostMs = 0) => {
        mockRequest.mockImplementation(async (config: any, handler?: any) => {
            if (config.method === HttpMethod.POST) {
                if (post instanceof Error) throw post;
                if (handler) return post;
                return { status: 200, data: post };
            }
            const id = config.params.eval_id;
            getCalls.push({ id, timeout: config.timeout, at: now });
            now += getCostMs;
            const queue = gets[id];
            const reply = queue.length > 1 ? queue.shift()! : queue[0];
            if (reply instanceof Error) throw reply;
            return handler ? ResponseHandler.parse(reply as any, handler) : reply;
        });
    };
    const posts = () => mockRequest.mock.calls.filter(call => call[0].method === HttpMethod.POST);

    beforeEach(() => {
        __clearRegistryCache();
        (axios.get as jest.Mock).mockReset().mockResolvedValue({ data: { result: [
            { name: 'factual_accuracy', config: { required_keys: ['query', 'response'] } },
            { name: 'agent_fixture', eval_type: 'agent', config: { required_keys: ['query', 'response'] } },
        ] } });
        evaluator = new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture' });
        mockRequest = (evaluator as any).request;
        mockRequest.mockReset();
        now = 0;
        sleeps = [];
        getCalls = [];
        (evaluator as any)._pollNow = () => now;
        (evaluator as any)._pollSleep = async (ms: number) => { sleeps.push(ms); now += ms; };
    });

    it('submits a batch once as async and returns polled rows in input order', async () => {
        // Row 1 finishes before row 0.
        route(ack(['id-a', 'id-b']), { 'id-a': [pending, processing, completed('id-a', 0.1)], 'id-b': [completed('id-b', 0.2)] });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs, { modelName: 'test-model' });

        expect(posts()).toHaveLength(1);
        expect(posts()[0]).toHaveLength(1); // no response handler: the acknowledgement keeps its eval_ids
        expect(posts()[0][0]).toEqual({
            method: HttpMethod.POST,
            url: EVAL_URL,
            json: {
                eval_name: 'factual_accuracy', inputs: batchInputs, model: 'test-model', span_id: undefined,
                custom_eval_name: undefined, trace_eval: false, is_async: true, error_localizer: false,
            },
            timeout: NaN,
            retry_attempts: 1,
        });
        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-b', 'id-a', 'id-a']);
        const get = mockRequest.mock.calls.find(call => call[0].method === HttpMethod.GET)!;
        expect(get[0]).toMatchObject({ method: HttpMethod.GET, url: EVAL_URL, params: { eval_id: 'id-a' }, retry_attempts: 1 });
        expect(typeof get[1]).toBe('function');
        expect(sleeps).toEqual([2000, 4000, 8000]);
        expect(result.status).toBe('completed');
        expect(result.reasonCode).toBe('EVALUATION_COMPLETED');
        expect(result.eval_results.map(row => [row?.eval_id, row?.output, row?.reason, row?.failure]))
            .toEqual([['id-a', 0.1, 'EVALUATION_COMPLETED', false], ['id-b', 0.2, 'EVALUATION_COMPLETED', false]]);
        expect(JSON.stringify(result)).not.toContain('BACKEND_REASON_TEXT');
    });

    it('keeps a single non-agent row on the blocking request', async () => {
        mockRequest.mockResolvedValue({ eval_results: [{ name: 'factual_accuracy', output: 1, reason: '', runtime: 0 }] });

        const result = await evaluator.evaluate('factual_accuracy', { query: 'q', response: 'r' });

        expect(mockRequest).toHaveBeenCalledTimes(1);
        expect(mockRequest.mock.calls[0][0].json.is_async).toBe(false);
        expect(mockRequest.mock.calls[0][0].retry_attempts).toBeUndefined();
        expect(typeof mockRequest.mock.calls[0][1]).toBe('function');
        expect(sleeps).toEqual([]);
        expect(result.status).toBe('completed');
    });

    it('treats a single row with one list-valued field as a single row', async () => {
        mockRequest.mockResolvedValue({ eval_results: [{ name: 'factual_accuracy', output: 1, reason: '', runtime: 0 }] });

        await evaluator.evaluate('factual_accuracy', { query: 'q', response: ['r1', 'r2'] });

        expect(mockRequest).toHaveBeenCalledTimes(1);
        expect(mockRequest.mock.calls[0][0].json.is_async).toBe(false);
    });

    it('counts rows from the first mapped payload input, not the shortest input', async () => {
        route(ack(['id-a', 'id-b']), { 'id-a': [completed('id-a', 0.1)], 'id-b': [completed('id-b', 0.2)] });

        // Mapping puts query first; the scalar response is sent as a one-element array.
        await evaluator.evaluate('factual_accuracy', { response: 'r', query: ['q1', 'q2'] });

        expect(posts()).toHaveLength(1);
        expect(posts()[0][0].json).toMatchObject({ is_async: true, inputs: { query: ['q1', 'q2'], response: ['r'] } });
        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-b']);
    });

    it('keeps a single agent row on one blocking request even with cached agent metadata', async () => {
        const registry = await loadRegistry({ baseUrl: 'https://api.futureagi.com' });
        expect(registry.agent_fixture.eval_type).toBe('agent');
        (axios.get as jest.Mock).mockClear();
        mockRequest.mockResolvedValue({ eval_results: [{ name: 'agent_fixture', eval_id: 'id-agent', output: 0.7, runtime: 0 }] });

        const result = await evaluator.evaluate('agent_fixture', { query: 'q', response: 'r' });

        expect(axios.get).not.toHaveBeenCalled();
        expect(mockRequest).toHaveBeenCalledTimes(1);
        expect(mockRequest.mock.calls[0][0]).toMatchObject({ method: HttpMethod.POST, json: { is_async: false } });
        expect(result.eval_results).toHaveLength(1);
        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-agent', output: 0.7 });
    });

    it.each([true, false])('an explicit isAsync=%s on a batch keeps one request and never polls', async (isAsync) => {
        mockRequest.mockResolvedValue({ eval_results: [{ name: 'factual_accuracy', output: 1, reason: '', runtime: 0 }] });

        await evaluator.evaluate('factual_accuracy', batchInputs, { isAsync });

        expect(mockRequest).toHaveBeenCalledTimes(1);
        expect(mockRequest.mock.calls[0][0].json.is_async).toBe(isAsync);
        expect(typeof mockRequest.mock.calls[0][1]).toBe('function');
        expect(sleeps).toEqual([]);
    });

    it('backs off 2 s to 10 s and stops at one 600 s deadline without raising', async () => {
        route(ack(['id-a', 'id-b']), { 'id-a': [pending], 'id-b': [pending] });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(sleeps.slice(0, 4)).toEqual([2000, 4000, 8000, 10000]);
        expect(Math.max(...sleeps)).toBe(10000);
        expect(sleeps.reduce((sum, ms) => sum + ms, 0)).toBe(DEADLINE_MS);
        for (const call of getCalls) {
            expect(call.at).toBeLessThan(DEADLINE_MS);
            expect(call.timeout).toBe(DEADLINE_MS - call.at);
        }
        expect(posts()).toHaveLength(1);
        expect(result.status).toBe('incomplete');
        expect(result.reasonCode).toBe('EVALUATION_INCOMPLETE');
        expect(result.eval_results).toEqual([
            { name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_INCOMPLETE', runtime: 0, eval_id: 'id-a' },
            { name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_INCOMPLETE', runtime: 0, eval_id: 'id-b' },
        ]);
    });

    it('bounds each GET by the time left when polls themselves take time', async () => {
        route(ack(['id-a', 'id-b']), { 'id-a': [pending], 'id-b': [pending] }, 45_000);

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(getCalls.length).toBeGreaterThan(0);
        for (const call of getCalls) {
            expect(call.at).toBeLessThan(DEADLINE_MS);
            expect(call.timeout).toBeGreaterThan(0);
            expect(call.timeout).toBeLessThanOrEqual(DEADLINE_MS - call.at);
        }
        expect(result.status).toBe('incomplete');
        expect(result.eval_results.map(row => row?.eval_id)).toEqual(['id-a', 'id-b']);
    });

    it('maps failed rows without backend text next to completed rows', async () => {
        route(ack(['id-a', 'id-b', 'id-c']), {
            'id-a': [completed('id-a', 0.5)], 'id-b': [failed('id-b', null)], 'id-c': [failed('id-c', 0.1)],
        });

        const result = await evaluator.evaluate('factual_accuracy', { query: ['q1', 'q2', 'q3'], response: ['r1', 'r2', 'r3'] });

        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: 0.5, failure: false, reason: 'EVALUATION_COMPLETED' });
        expect(result.eval_results[1]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_FAILED', runtime: 0, eval_id: 'id-b',
        });
        expect(result.eval_results[2]).toMatchObject({ eval_id: 'id-c', output: 0.1, failure: true, reason: 'EVALUATION_FAILED' });
        expect(result.status).toBe('incomplete');
        const text = JSON.stringify(result);
        expect(text).not.toContain('BACKEND_DENIAL_TEXT');
        expect(text).not.toContain('BACKEND_DENIAL_CODE');
        expect(text).not.toContain('BACKEND_REASON_TEXT');
    });

    it('reports a failed verdict batch as failed when every row has an output', async () => {
        route(ack(['id-a', 'id-b']), { 'id-a': [completed('id-a', 0.9)], 'id-b': [failed('id-b', 0.1)] });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(result.status).toBe('failed');
        expect(result.reasonCode).toBe('EVALUATION_FAILED');
    });

    it('stops polling an id the server rejects and retries a transient poll error', async () => {
        route(ack(['id-a', 'id-b']), {
            'id-a': [{ status: 400, data: { status: false, result: 'BACKEND_UNKNOWN_ID_TEXT' } }],
            'id-b': [{ status: 503, data: {} }, new Error('socket hang up'), completed('id-b', 0.3)],
        });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(getCalls.filter(call => call.id === 'id-a')).toHaveLength(1);
        expect(getCalls.filter(call => call.id === 'id-b')).toHaveLength(3);
        expect(result.eval_results[0]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0, eval_id: 'id-a',
        });
        expect(result.eval_results[1]).toMatchObject({ eval_id: 'id-b', output: 0.3, reason: 'EVALUATION_COMPLETED' });
        expect(result.status).toBe('incomplete');
        expect(JSON.stringify(result)).not.toContain('BACKEND_UNKNOWN_ID_TEXT');
    });

    it('treats an unknown status as a terminal invalid row', async () => {
        route(ack(['id-a', 'id-b']), {
            'id-a': [{ status: 200, data: { status: true, result: { eval_status: 'mystery', result: {} } } }],
            'id-b': [completed('id-b', 0.3)],
        });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(getCalls.filter(call => call.id === 'id-a')).toHaveLength(1);
        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: null, reason: 'EVALUATION_RESULT_INVALID' });
        expect(result.status).toBe('incomplete');
    });

    it.each([
        ['a rejected request', new Error('HTTP 500'), 'EVALUATION_REQUEST_FAILED'],
        ['a backend refusal', { status: false, result: 'BACKEND_REFUSAL_TEXT' }, 'EVALUATION_REQUEST_FAILED'],
        ['an empty acknowledgement', { status: true, result: [] }, 'EVALUATION_RESULT_INVALID'],
        ['no evaluations', { status: true, result: [{ evaluations: [] }] }, 'EVALUATION_RESULT_INVALID'],
    ])('returns an incomplete row, never resubmitting, on %s', async (_label, post, reason) => {
        route(post, {});

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(posts()).toHaveLength(1);
        expect(getCalls).toEqual([]);
        expect(result).toEqual({
            eval_results: [{ name: 'factual_accuracy', output: null, failure: true, reason, runtime: 0 }],
            status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE', warnings: [],
        });
    });

    it('keeps polling rows whose id is present when another row has none', async () => {
        route({ status: true, result: [{ evaluations: [{ name: 'factual_accuracy' }, { name: 'factual_accuracy', eval_id: 'id-b' }] }] },
            { 'id-b': [completed('id-b', 0.4)] });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(result.eval_results[0]).toEqual({ name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 });
        expect(result.eval_results[1]).toMatchObject({ eval_id: 'id-b', output: 0.4 });
        expect(result.status).toBe('incomplete');
    });
});
