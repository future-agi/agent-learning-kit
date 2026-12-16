import { Evaluator, EvalResponseHandler } from '../evaluator';
import { BoundedExecutor, HttpClient, HttpMethod, ResponseHandler } from '../core';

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
const singleInputs = { query: 'q', response: 'r' };
const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const timedOut = (id: string, seconds = 600) =>
    `EVALUATION_INCOMPLETE: timed out after ${seconds} seconds; fetch eval_id ${id} later with Evaluator.getExecution()`;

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
    // Point the spied transport and the fake clock at this client.
    const useEvaluator = (client: Evaluator) => {
        evaluator = client;
        mockRequest = (evaluator as any).request;
        mockRequest.mockReset();
        (evaluator as any)._pollNow = () => now;
        (evaluator as any)._pollSleep = async (ms: number) => { sleeps.push(ms); now += ms; };
    };

    beforeEach(() => {
        __clearRegistryCache();
        // The registry fetches through a private axios.create() instance.
        (axios.create as jest.Mock).mockReturnValue(axios);
        (axios.get as jest.Mock).mockReset().mockResolvedValue({ status: 200, data: { result: [
            { name: 'factual_accuracy', config: { required_keys: ['query', 'response'] } },
            { name: 'agent_fixture', eval_type: 'agent', config: { required_keys: ['query', 'response'] } },
        ] } });
        now = 0;
        sleeps = [];
        getCalls = [];
        useEvaluator(new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture' }));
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
            headers: { 'Idempotency-Key': expect.stringMatching(UUID_V4) },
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

    it.each([
        { kind: 'string', first: 'a multi-character query' },
        { kind: 'dict', first: { a: 'one', b: 'two' } },
    ])('counts a $kind first input as one row, submitted async and polled once', async ({ first }) => {
        route(ack(['id-a']), { 'id-a': [completed('id-a', 1)] });

        // The runtime also accepts native objects and serializes them for the API.
        const result = await evaluator.evaluate('factual_accuracy', { query: first as any, response: 'r' });

        expect(posts()).toHaveLength(1);
        expect(posts()[0][0].json.is_async).toBe(true);
        expect(posts()[0][0].retry_attempts).toBe(1);
        expect(posts()[0]).toHaveLength(1);
        // One row, not one per character or key.
        expect(getCalls.map(call => call.id)).toEqual(['id-a']);
        expect(sleeps).toEqual([2000]);
        expect(result.eval_results).toHaveLength(1);
        expect(result.status).toBe('completed');
    });

    it('treats a single row with one list-valued field as a single row', async () => {
        route(ack(['id-a']), { 'id-a': [completed('id-a', 1)] });

        const result = await evaluator.evaluate('factual_accuracy', { query: 'q', response: ['r1', 'r2'] });

        expect(posts()).toHaveLength(1);
        expect(posts()[0][0].json.is_async).toBe(true);
        expect(getCalls.map(call => call.id)).toEqual(['id-a']);
        expect(result.eval_results).toHaveLength(1);
    });

    it('submits a single row once as async, polls until complete, and returns the blocking shape', async () => {
        route(ack(['id-a']), { 'id-a': [pending, processing, completed('id-a', 0.8)] });

        const polled = await evaluator.evaluate('factual_accuracy', singleInputs, { modelName: 'test-model' });

        expect(posts()).toHaveLength(1);
        expect(posts()[0]).toHaveLength(1);
        expect(posts()[0][0]).toEqual({
            method: HttpMethod.POST,
            url: EVAL_URL,
            json: {
                eval_name: 'factual_accuracy', inputs: { query: ['q'], response: ['r'] }, model: 'test-model', span_id: undefined,
                custom_eval_name: undefined, trace_eval: false, is_async: true, error_localizer: false,
            },
            timeout: NaN,
            retry_attempts: 1,
            headers: { 'Idempotency-Key': expect.stringMatching(UUID_V4) },
        });
        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-a', 'id-a']);
        expect(sleeps).toEqual([2000, 4000, 8000]);

        // The same verdict from one blocking request, parsed by the real response handler.
        mockRequest.mockReset();
        mockRequest.mockImplementation(async (config: any, handler?: any) => {
            if (config.method !== HttpMethod.POST) throw new Error('unexpected GET');
            return ResponseHandler.parse({ status: 200, data: { status: true, result: [{ evaluations: [{
                eval_id: 'id-a', name: 'factual_accuracy', reason: 'BACKEND_REASON_TEXT', runtime: 1.5,
                model: 'turing_flash', output_type: 'score', value: 0.8, error_localizer_enabled: false,
            }] }] } } as any, handler);
        });
        const blocking = await evaluator.evaluate('factual_accuracy', singleInputs, { modelName: 'test-model', isAsync: false });

        expect(polled).toEqual(blocking);
        expect(polled.eval_results[0]).toHaveProperty('error_localizer', null);
        expect(polled).toMatchObject({ status: 'completed', reasonCode: 'EVALUATION_COMPLETED', warnings: [] });
        expect(polled.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: 0.8, reason: 'EVALUATION_COMPLETED', failure: false, runtime: 1.5 });
    });

    // A polled record goes through the same parser as a blocking response, so
    // missing fields get the same defaults and array metadata maps the same way.
    // The non-number runtime and non-string model check they pass through uncoerced.
    const sparseRecord = (withId: boolean) => ({
        ...(withId ? { eval_id: 'id-a' } : {}), input_data: {}, runtime: '1.5', model: { id: 'turing_flash' },
        value: 0.4, error_localizer_enabled: false, metadata: ['legacy-array-metadata'],
    });
    const pollThenBlock = async (record: Record<string, any>) => {
        route(ack(['id-a']), { 'id-a': [pending, { status: 200, data: { status: true, result: { eval_status: 'completed', result: record } } }] });
        const polled = await evaluator.evaluate('factual_accuracy', singleInputs);
        expect(posts()).toHaveLength(1);
        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-a']);

        mockRequest.mockReset();
        mockRequest.mockImplementation(async (config: any, handler?: any) => {
            if (config.method !== HttpMethod.POST) throw new Error('unexpected GET');
            return ResponseHandler.parse({ status: 200, data: { status: true, result: [{ evaluations: [record] }] } } as any, handler);
        });
        const blocking = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
        return { polled, blocking };
    };

    it('maps a polled record missing reason, output_type and name exactly as the blocking parser does', async () => {
        const { polled, blocking } = await pollThenBlock(sparseRecord(true));

        // Same keys (undefined ones included) and same values as the blocking result.
        expect(polled).toStrictEqual(blocking);
        // Parsed values are null-prototype snapshots, so spell them out with toEqual.
        expect(polled.eval_results[0]).toEqual({
            name: '', output: 0.4, reason: 'EVALUATION_COMPLETED', runtime: '1.5', output_type: undefined, eval_id: 'id-a',
            model: { id: 'turing_flash' }, error_localizer_enabled: false, error_localizer: null, data: undefined, failure: false,
            metadata: { usage: {}, cost: {}, explanation: {} }, metrics: undefined,
        });
        expect(polled).toMatchObject({ status: 'completed', reasonCode: 'EVALUATION_COMPLETED', warnings: [] });
    });

    it('fills a missing eval_id from the polled id and otherwise matches the blocking row exactly', async () => {
        const { polled, blocking } = await pollThenBlock(sparseRecord(false));

        expect(blocking.eval_results[0]?.eval_id).toBeUndefined();
        expect(polled.eval_results[0]?.eval_id).toBe('id-a');
        expect(polled).toStrictEqual({ ...blocking, eval_results: [{ ...blocking.eval_results[0], eval_id: 'id-a' }] });
        expect(polled.eval_results[0]?.name).toBe('');
        expect(polled.eval_results[0]?.metadata).toEqual({ usage: {}, cost: {}, explanation: {} });
    });

    it('sends a single row with isAsync=false as one blocking request and never polls', async () => {
        mockRequest.mockImplementation(async (config: any, handler?: any) => {
            if (config.method !== HttpMethod.POST) throw new Error('unexpected GET');
            return ResponseHandler.parse({ status: 200, data: { status: true, result: [{ evaluations: [
                { eval_id: 'id-a', name: 'factual_accuracy', output_type: 'score', value: 0.8 },
            ] }] } } as any, handler);
        });

        const result = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });

        expect(mockRequest).toHaveBeenCalledTimes(1);
        const [config, handler] = mockRequest.mock.calls[0];
        expect(config.method).toBe(HttpMethod.POST);
        expect(config.json.is_async).toBe(false);
        expect(config.retry_attempts).toBe(1);
        expect(config.headers).toEqual({ 'Idempotency-Key': expect.stringMatching(UUID_V4) });
        expect(handler).toBe(EvalResponseHandler);
        expect(getCalls).toEqual([]);
        expect(sleeps).toEqual([]);
        expect(result.status).toBe('completed');
        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: 0.8 });
    });

    it('reports a single row still running at the deadline as timed out with its eval_id, posting once', async () => {
        route(ack(['id-a']), { 'id-a': [pending] });

        const result = await evaluator.evaluate('factual_accuracy', singleInputs);

        expect(posts()).toHaveLength(1);
        expect(getCalls.length).toBeGreaterThan(0);
        expect(getCalls.every(call => call.id === 'id-a' && call.at < DEADLINE_MS)).toBe(true);
        expect(sleeps.reduce((sum, ms) => sum + ms, 0)).toBe(DEADLINE_MS);
        expect(result.status).toBe('incomplete');
        expect(result.reasonCode).toBe('EVALUATION_INCOMPLETE');
        expect(result.eval_results).toEqual([
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-a'), runtime: 0, eval_id: 'id-a' },
        ]);
        expect(result.eval_results[0]?.reason).toContain('timed out after 600 seconds');
        expect(result.eval_results[0]?.reason).toContain('id-a');
    });

    it.each([
        { label: 'per-call', client: undefined, call: 30, used: 30 },
        { label: 'client', client: 45, call: undefined, used: 45 },
        { label: 'per-call over client', client: 45, call: 30, used: 30 },
    ])('times out at the $label pollTimeout and states those seconds in the reason', async ({ client, call, used }) => {
        if (client !== undefined) useEvaluator(new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture', pollTimeout: client }));
        route(ack(['id-a']), { 'id-a': [pending] });

        const result = await evaluator.evaluate('factual_accuracy', singleInputs, call === undefined ? {} : { pollTimeout: call });

        expect(posts()).toHaveLength(1);
        expect(posts()[0][0].json).not.toHaveProperty('poll_timeout');
        expect(posts()[0][0].json).not.toHaveProperty('pollTimeout');
        expect(getCalls.length).toBeGreaterThan(0);
        expect(getCalls.every(c => c.id === 'id-a' && c.at <= used * 1000 - 2000)).toBe(true);
        // Polling stops once less than the 2 s minimum poll window remains.
        const slept = sleeps.reduce((sum, ms) => sum + ms, 0);
        expect(slept).toBeLessThanOrEqual(used * 1000);
        expect(slept).toBeGreaterThan(used * 1000 - 2000);
        expect(result.status).toBe('incomplete');
        expect(result.eval_results).toEqual([
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-a', used), runtime: 0, eval_id: 'id-a' },
        ]);
        expect(result.eval_results[0]?.reason).toContain(`timed out after ${used} seconds`);
        expect(result.eval_results[0]?.reason).toContain('eval_id id-a');
        expect(result.eval_results[0]?.reason).toContain('Evaluator.getExecution()');
    });

    it.each([0, -1, -0.5, NaN, Infinity, -Infinity, '30', null, true])('rejects pollTimeout %p on the client and per call', async value => {
        expect(() => new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture', pollTimeout: value as any }))
            .toThrow('EVALUATION_CONFIG_INVALID');
        await expect(evaluator.evaluate('factual_accuracy', singleInputs, { pollTimeout: value as any }))
            .rejects.toThrow('EVALUATION_CONFIG_INVALID');
        await expect(evaluator.evaluate('factual_accuracy', singleInputs, { pollTimeout: value as any, isAsync: false }))
            .rejects.toThrow('EVALUATION_CONFIG_INVALID');
        expect(mockRequest).not.toHaveBeenCalled();
    });

    it('sends a fresh UUID Idempotency-Key on each POST, whatever isAsync is, and none on the GET polls', async () => {
        route(ack(['id-a']), { 'id-a': [pending, completed('id-a', 0.5)] });

        await evaluator.evaluate('factual_accuracy', singleInputs);
        await evaluator.evaluate('factual_accuracy', singleInputs);
        await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
        await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: true });

        expect(posts().map(call => call[0].json.is_async)).toEqual([true, true, false, true]);
        const keys = posts().map(call => call[0].headers?.['Idempotency-Key']);
        expect(keys).toHaveLength(4);
        for (const key of keys) expect(key).toMatch(UUID_V4);
        expect(new Set(keys).size).toBe(4);
        const gets = mockRequest.mock.calls.filter(call => call[0].method === HttpMethod.GET);
        expect(gets.length).toBeGreaterThanOrEqual(3);
        for (const get of gets) expect(get[0]).not.toHaveProperty('headers');
    });

    it('counts rows from the first mapped payload input, not the shortest input', async () => {
        route(ack(['id-a', 'id-b']), { 'id-a': [completed('id-a', 0.1)], 'id-b': [completed('id-b', 0.2)] });

        // Mapping puts query first; the scalar response is sent as a one-element array.
        await evaluator.evaluate('factual_accuracy', { response: 'r', query: ['q1', 'q2'] });

        expect(posts()).toHaveLength(1);
        expect(posts()[0][0].json).toMatchObject({ is_async: true, inputs: { query: ['q1', 'q2'], response: ['r'] } });
        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-b']);
    });

    it('submits a single agent row async and polls it once, using cached agent metadata', async () => {
        const registry = await loadRegistry({ baseUrl: 'https://api.futureagi.com' });
        expect(registry.agent_fixture.eval_type).toBe('agent');
        (axios.get as jest.Mock).mockClear();
        route(ack(['id-agent']), { 'id-agent': [completed('id-agent', 0.7)] });

        const result = await evaluator.evaluate('agent_fixture', { query: 'q', response: 'r' });

        expect(axios.get).not.toHaveBeenCalled();
        expect(posts()).toHaveLength(1);
        expect(posts()[0][0]).toMatchObject({ method: HttpMethod.POST, json: { eval_name: 'agent_fixture', is_async: true } });
        expect(getCalls.map(call => call.id)).toEqual(['id-agent']);
        expect(result.eval_results).toHaveLength(1);
        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-agent', output: 0.7 });
    });

    it.each([true, false])('an explicit isAsync=%s on a batch keeps one request and never polls', async (isAsync) => {
        mockRequest.mockResolvedValue({ eval_results: [{ name: 'factual_accuracy', output: 1, reason: '', runtime: 0 }] });

        await evaluator.evaluate('factual_accuracy', batchInputs, { isAsync });

        expect(mockRequest).toHaveBeenCalledTimes(1);
        expect(mockRequest.mock.calls[0][0].json.is_async).toBe(isAsync);
        expect(typeof mockRequest.mock.calls[0][1]).toBe('function');
        // Both explicit values carry a key on their single POST.
        expect(mockRequest.mock.calls[0][0].headers).toEqual({ 'Idempotency-Key': expect.stringMatching(UUID_V4) });
        // Neither explicit value lets the transport resend the evaluation.
        expect(mockRequest.mock.calls[0][0].retry_attempts).toBe(1);
        expect(sleeps).toEqual([]);
    });

    it.each([
        { kind: 'transport timeout', reply: () => Promise.reject(new Error('timeout of 200ms exceeded')) },
        { kind: 'HTTP 503', reply: () => Promise.resolve({ status: 503, data: {} }) },
    ])('sends an explicit isAsync=false POST exactly once through the real transport on a $kind', async ({ reply }) => {
        // The real HttpClient.request retry loop over a stub axios instance.
        const axiosRequest = jest.fn(reply);
        const transport = Object.assign(Object.create(HttpClient.prototype), {
            _baseUrl: 'https://api.futureagi.com',
            _axiosInstance: { request: axiosRequest },
            _executor: new BoundedExecutor(1, 1),
            _defaultTimeout: 200, _defaultRetryAttempts: 3, _defaultRetryDelay: 1,
        });
        const realRequest = (config: any, handler?: any) => HttpClient.prototype.request.call(transport as any, config, handler);

        // Control: without retry_attempts this transport retries an idempotent GET three times.
        await expect(realRequest({ method: HttpMethod.GET, url: EVAL_URL }, EvalResponseHandler)).rejects.toThrow();
        expect(axiosRequest).toHaveBeenCalledTimes(3);
        axiosRequest.mockClear();

        mockRequest.mockImplementation(realRequest);
        const result = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });

        expect(posts()).toHaveLength(1);
        expect(axiosRequest).toHaveBeenCalledTimes(1);
        expect(getCalls).toEqual([]);
        expect(result).toEqual({
            eval_results: [{ name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0 }],
            status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE', warnings: [],
        });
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
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-a'), runtime: 0, eval_id: 'id-a' },
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-b'), runtime: 0, eval_id: 'id-b' },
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

    it('sends no GET and does not sleep when pollTimeout is below the 2 s minimum poll window', async () => {
        route(ack(['id-a']), { 'id-a': [completed('id-a', 0.5)] });

        const result = await evaluator.evaluate('factual_accuracy', singleInputs, { pollTimeout: 1 });

        expect(posts()).toHaveLength(1);
        expect(getCalls).toEqual([]);
        expect(sleeps).toEqual([]);
        expect(result.status).toBe('incomplete');
        expect(result.reasonCode).toBe('EVALUATION_INCOMPLETE');
        expect(result.eval_results).toEqual([
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-a', 1), runtime: 0, eval_id: 'id-a' },
        ]);
    });

    it('still fetches when exactly 2 s remain after the first sleep', async () => {
        route(ack(['id-a']), { 'id-a': [completed('id-a', 0.5)] });

        const result = await evaluator.evaluate('factual_accuracy', singleInputs, { pollTimeout: 4 });

        expect(sleeps).toEqual([2000]);
        expect(getCalls).toEqual([{ id: 'id-a', timeout: 2000, at: 2000 }]);
        expect(result.status).toBe('completed');
        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: 0.5, reason: 'EVALUATION_COMPLETED', failure: false });
    });

    it.each([
        { pollTimeout: 3, expectedSleeps: [2000], expectedGets: [] },
        { pollTimeout: 7, expectedSleeps: [2000, 4000], expectedGets: [{ id: 'id-a', timeout: 5000, at: 2000 }] },
    ])('sends no further GET once a sleep leaves less than 2 s (pollTimeout $pollTimeout)', async ({ pollTimeout, expectedSleeps, expectedGets }) => {
        route(ack(['id-a']), { 'id-a': [pending] });

        const result = await evaluator.evaluate('factual_accuracy', singleInputs, { pollTimeout });

        expect(posts()).toHaveLength(1);
        expect(sleeps).toEqual(expectedSleeps);
        expect(getCalls).toEqual(expectedGets);
        expect(result.status).toBe('incomplete');
        expect(result.eval_results).toEqual([
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-a', pollTimeout), runtime: 0, eval_id: 'id-a' },
        ]);
    });

    it('skips the remaining rows of a round once less than 2 s is left', async () => {
        // Row 0's GET takes 1.5 s, leaving 1.5 s for row 1.
        route(ack(['id-a', 'id-b']), { 'id-a': [pending], 'id-b': [pending] }, 1_500);

        const result = await evaluator.evaluate('factual_accuracy', batchInputs, { pollTimeout: 5 });

        expect(sleeps).toEqual([2000]);
        expect(getCalls).toEqual([{ id: 'id-a', timeout: 3000, at: 2000 }]);
        expect(result.status).toBe('incomplete');
        expect(result.eval_results).toEqual([
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-a', 5), runtime: 0, eval_id: 'id-a' },
            { name: 'factual_accuracy', output: null, failure: true, reason: timedOut('id-b', 5), runtime: 0, eval_id: 'id-b' },
        ]);
    });

    it('keeps inner failure details without putting backend text into diagnostics', async () => {
        route(ack(['id-a', 'id-b', 'id-c']), {
            'id-a': [completed('id-a', 0.5)], 'id-b': [failed('id-b', null)], 'id-c': [failed('id-c', 0.1)],
        });

        const result = await evaluator.evaluate('factual_accuracy', { query: ['q1', 'q2', 'q3'], response: ['r1', 'r2', 'r3'] });

        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: 0.5, failure: false, reason: 'EVALUATION_COMPLETED' });
        expect(result.eval_results[1]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_FAILED', runtime: 0, eval_id: 'id-b', status_code: 402,
        });
        expect(result.eval_results[1]?.error_message).toBe('BACKEND_DENIAL_TEXT');
        expect(result.eval_results[2]).toMatchObject({ eval_id: 'id-c', output: null, failure: true, reason: 'EVALUATION_FAILED', status_code: 402 });
        expect(result.eval_results[2]?.error_message).toBe('BACKEND_DENIAL_TEXT');
        expect(result.status).toBe('incomplete');
        const text = JSON.stringify(result);
        expect(text).not.toContain('BACKEND_DENIAL_TEXT');
        expect(text).not.toContain('BACKEND_DENIAL_CODE');
        expect(text).not.toContain('BACKEND_REASON_TEXT');
    });

    it.each([
        { inner: null, fields: { error_message: 'Too many evaluations', denial: { code: 'rate_limited' } }, message: 'Too many evaluations', code: 429 },
        { inner: 'No verdict', fields: { reason: 'Quota exhausted', denial: { code: 'FREE_TIER_LIMIT' } }, message: 'Quota exhausted', code: 402 },
        { inner: 'Worker stopped', fields: {}, message: 'Worker stopped', code: undefined },
    ])('finalizes a failed non-record result: $message', async ({ inner, fields, message, code }) => {
        route(ack(['id-a', 'id-b']), {
            'id-a': [{ status: 200, data: { status: true, result: { eval_status: 'failed', result: inner, ...fields } } }],
            'id-b': [completed('id-b', 0.3)],
        });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);
        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-b']);
        const row = result.eval_results[0];
        expect(row).toMatchObject({ eval_id: 'id-a', output: null, failure: true, reason: 'EVALUATION_FAILED' });
        expect(row?.error_message).toBe(message);
        expect(row?.status_code).toBe(code);
        expect(JSON.stringify(result)).not.toContain(message);
        expect(result.eval_results[1]?.output).toBe(0.3);
    });

    it('keeps the batch failed but discards the score from a failed execution', async () => {
        route(ack(['id-a', 'id-b']), { 'id-a': [completed('id-a', 0.9)], 'id-b': [failed('id-b', 0.1)] });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(result.eval_results.map(row => row?.output)).toEqual([0.9, null]);
        expect(result.status).toBe('failed');
        expect(result.reasonCode).toBe('EVALUATION_FAILED');
    });

    it.each([400, 401, 403])('stops polling after HTTP %i', async status => {
        route(ack(['id-a', 'id-b']), {
            'id-a': [{ status, data: { status: false, result: 'BACKEND_UNKNOWN_ID_TEXT' } }],
            'id-b': [completed('id-b', 0.3)],
        });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-b']);
        expect(result.eval_results[0]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0, eval_id: 'id-a',
        });
        expect(result.eval_results[1]).toMatchObject({ eval_id: 'id-b', output: 0.3, reason: 'EVALUATION_COMPLETED' });
        expect(result.status).toBe('incomplete');
        expect(JSON.stringify(result)).not.toContain('BACKEND_UNKNOWN_ID_TEXT');
    });

    it.each([
        ...[404, 408, 429, 503].map(status => ({ kind: `HTTP ${status}`, first: { status, data: {} } })),
        { kind: 'dropped connection', first: new Error('socket hang up') },
        { kind: 'transport timeout', first: new Error('timed out') },
        { kind: 'unreadable body', first: { status: 200, data: '{' } },
        { kind: 'transport error with rejection-like text', first: new Error('EVALUATION_POLL_REJECTED') },
    ])('retries $kind and completes on the next GET', async ({ first }) => {
        route(ack(['id-a', 'id-b']), {
            'id-a': [first, completed('id-a', 0.2)],
            'id-b': [completed('id-b', 0.3)],
        });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);
        expect(posts()).toHaveLength(1);
        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-b', 'id-a']);
        expect(result.eval_results.map(row => row?.output)).toEqual([0.2, 0.3]);
        expect(result.status).toBe('completed');
    });

    it.each([
        { kind: 'unknown eval_status', status: true, payload: { eval_status: 'mystery', result: {} } },
        { kind: 'status false', status: false, payload: { eval_status: 'completed', result: { output: 1 } } },
        { kind: 'completed without a record', status: true, payload: { eval_status: 'completed', result: 'not a record' } },
    ])('treats HTTP 200 with $kind as a terminal invalid row', async ({ status, payload }) => {
        route(ack(['id-a', 'id-b']), {
            'id-a': [{ status: 200, data: { status, result: payload } }],
            'id-b': [completed('id-b', 0.3)],
        });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);

        expect(getCalls.map(call => call.id)).toEqual(['id-a', 'id-b']);
        expect(result.eval_results).toHaveLength(2);
        expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID' });
        expect(result.eval_results[1]).toMatchObject({ eval_id: 'id-b', output: 0.3 });
        expect(result.status).toBe('incomplete');
    });

    it.each([
        ['a rejected request', new Error('HTTP 500'), 'EVALUATION_REQUEST_FAILED'],
        ['a backend refusal', { status: false, result: 'BACKEND_REFUSAL_TEXT' }, 'EVALUATION_REQUEST_FAILED'],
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

    it.each([
        { kind: 'empty result', post: { status: true, result: [] }, expected: [] },
        { kind: 'empty id list', post: ack([]), expected: [] },
        { kind: 'too few ids', post: ack(['id-a']), expected: ['id-a'] },
        { kind: 'extra id', post: ack(['id-a', 'id-b', 'extra']), expected: ['id-a', 'id-b'] },
    ])('returns one result per input for a mismatched acknowledgement: $kind', async ({ post, expected }) => {
        route(post, { 'id-a': [completed('id-a', 0.1)], 'id-b': [completed('id-b', 0.2)] });

        const result = await evaluator.evaluate('factual_accuracy', batchInputs);
        expect(posts()).toHaveLength(1);
        expect(getCalls.map(call => call.id)).toEqual(expected);
        expect(result.eval_results).toHaveLength(2);
        expect(result.status).toBe(expected.length === 2 ? 'completed' : 'incomplete');
        result.eval_results.forEach((row, i) => {
            if (i < expected.length) expect(row).toMatchObject({ eval_id: expected[i], reason: 'EVALUATION_COMPLETED' });
            else expect(row).toEqual({ name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 });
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

    const emptyInputs = { query: [] as string[], response: [] as string[] };

    it.each([
        { label: 'one acknowledgement', ids: ['id-a'], polls: ['id-a', 'id-a'] },
        { label: 'two acknowledgements', ids: ['id-a', 'id-b'], polls: ['id-a', 'id-b', 'id-a'] },
    ])('polls what the backend acknowledged for an empty input list: $label', async ({ ids, polls }) => {
        route(ack(ids), { 'id-a': [pending, completed('id-a', 0.6)], 'id-b': [completed('id-b', 0.7)] });

        const result = await evaluator.evaluate('factual_accuracy', emptyInputs);

        expect(posts()).toHaveLength(1);
        expect(posts()[0][0]).toMatchObject({ json: { is_async: true, inputs: emptyInputs }, retry_attempts: 1 });
        expect(getCalls.map(call => call.id)).toEqual(polls);
        // One row per acknowledgement, in acknowledgement order, each with its eval_id.
        expect(result.eval_results.map(row => [row?.eval_id, row?.output, row?.reason, row?.failure]))
            .toEqual(ids.map(id => [id, id === 'id-a' ? 0.6 : 0.7, 'EVALUATION_COMPLETED', false]));
        expect(result.status).toBe('completed');
        expect(result.reasonCode).toBe('EVALUATION_COMPLETED');
    });

    it.each([
        { kind: 'an empty id list', post: ack([]) },
        { kind: 'an empty result', post: { status: true, result: [] } },
    ])('reports an empty input list acknowledged with $kind as an explicit failure, never an empty completed', async ({ post }) => {
        route(post, {});

        const result = await evaluator.evaluate('factual_accuracy', emptyInputs);

        expect(posts()).toHaveLength(1);
        expect(getCalls).toEqual([]);
        expect(result).toEqual({
            eval_results: [{ name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 }],
            status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE', warnings: [],
        });
    });
});
