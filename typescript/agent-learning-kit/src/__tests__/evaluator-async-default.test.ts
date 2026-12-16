import { Evaluator, EvalResponseHandler, isEvaluationHttpError } from '../evaluator';
import { EvalTemplateManager } from '../manager';
import {
    BoundedExecutor, DatasetNotFoundError, HttpClient, HttpMethod, InvalidAuthError, RateLimitError,
    ResponseHandler, SDKException, ServerError, ServiceUnavailableError,
} from '../core';

import fs from 'node:fs';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import path from 'node:path';
import axios, { AxiosError } from 'axios';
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

    // Routes the spied transport like the real client: the POST reply (HTTP 200)
    // and the GETs go through the handler the evaluator passes.
    const route = (post: any, gets: Record<string, Reply[]>, getCostMs = 0) => {
        mockRequest.mockImplementation(async (config: any, handler?: any) => {
            if (config.method === HttpMethod.POST) {
                if (post instanceof Error) throw post;
                const reply = { status: 200, data: post };
                return handler ? ResponseHandler.parse(reply as any, handler) : reply;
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
    // The async submission's handler: a 200 reply comes back as the same raw
    // response (so the acknowledgement keeps its eval_ids), and a refusal is
    // read as for a blocking request, keeping its top-level error_code.
    const expectSubmitHandler = (handler: any) => {
        expect(typeof handler).toBe('function');
        expect(handler).not.toBe(EvalResponseHandler);
        const reply = { status: 200, data: ack(['id-a']) };
        expect(ResponseHandler.parse(reply as any, handler)).toBe(reply);
        let refused: unknown;
        try {
            ResponseHandler.parse({ status: 402, data: { status: false, error_code: 'INSUFFICIENT_CREDITS' } } as any, handler);
        } catch (error) { refused = error; }
        expect(refused).toBeInstanceOf(Error);
        expect(refused).toHaveProperty('errorCode', 'INSUFFICIENT_CREDITS');
    };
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
        // Not the blocking parser: the acknowledgement is read raw and keeps its eval_ids.
        expectSubmitHandler(posts()[0][1]);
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
        expectSubmitHandler(posts()[0][1]);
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
        expectSubmitHandler(posts()[0][1]);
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
        { inner: null, fields: { error_message: 'Credit balance is zero', error_code: 'INSUFFICIENT_CREDITS' },
            message: 'Credit balance is zero', code: undefined },
        { inner: 'No verdict', fields: { reason: 'Daily cap reached', denial: { code: 'rate_limited', error_code: 'RATE_LIMITED' } },
            message: 'Daily cap reached', code: 429 },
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
        // A code on the poll result object or in its denial is not the row's own
        // record, so it is never read.
        expect(row).not.toHaveProperty('error_code');
        expect(JSON.stringify(result)).not.toContain(message);
        expect(result.eval_results[1]?.output).toBe(0.3);
    });

    // The shared failed fixture with extra fields on its polled record.
    const failedWith = (id: string, value: number | null, fields: Record<string, unknown>): Reply => {
        const { data } = failed(id, value) as { status: number; data: any };
        return { status: 200, data: { ...data, result: { ...data.result, result: { ...data.result.result, ...fields } } } };
    };
    // One blocking POST answered by the real response handler; never polls.
    const blockingReply = (reply: { status: number; data: any }) => {
        mockRequest.mockImplementation(async (config: any, handler?: any) => {
            if (config.method !== HttpMethod.POST) throw new Error('unexpected GET');
            return ResponseHandler.parse(reply as any, handler);
        });
    };

    it('carries the typed error_code of a failed polled row, with or without a verdict value', async () => {
        route(ack(['id-a', 'id-b', 'id-c']), {
            'id-a': [failedWith('id-a', null, { error_code: 'INSUFFICIENT_CREDITS' })],
            'id-b': [failedWith('id-b', 0.1, { error_code: 'INSUFFICIENT_CREDITS' })],
            'id-c': [completed('id-c', 0.5)],
        });

        const result = await evaluator.evaluate('factual_accuracy', { query: ['q1', 'q2', 'q3'], response: ['r1', 'r2', 'r3'] });

        // No verdict value: the failed fallback row.
        expect(result.eval_results[0]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_FAILED', runtime: 0, eval_id: 'id-a',
            status_code: 402, error_code: 'INSUFFICIENT_CREDITS',
        });
        // A value on a failed record: the row mapped by the blocking parser.
        expect(result.eval_results[1]).toMatchObject({
            eval_id: 'id-b', output: null, failure: true, reason: 'EVALUATION_FAILED', status_code: 402, error_code: 'INSUFFICIENT_CREDITS',
        });
        expect(result.eval_results[2]).not.toHaveProperty('error_code');
        expect(result.eval_results[0]?.error_message).toBe('BACKEND_DENIAL_TEXT');
        // The code is a public field and serialises; backend text still does not.
        const text = JSON.stringify(result);
        expect(text).toContain('"error_code":"INSUFFICIENT_CREDITS"');
        expect(text).not.toContain('BACKEND_DENIAL_TEXT');
        expect(text).not.toContain('BACKEND_DENIAL_CODE');
    });

    it('adds no error_code key when the server sends none, polled or blocking', async () => {
        route(ack(['id-a', 'id-b', 'id-c']), {
            'id-a': [completed('id-a', 0.5)], 'id-b': [failed('id-b', null)], 'id-c': [failed('id-c', 0.1)],
        });
        const polled = await evaluator.evaluate('factual_accuracy', { query: ['q1', 'q2', 'q3'], response: ['r1', 'r2', 'r3'] });
        for (const row of polled.eval_results) {
            expect(row).not.toHaveProperty('error_code');
            expect(Object.keys(row!)).not.toContain('error_code');
        }
        expect(JSON.stringify(polled)).not.toContain('error_code');

        mockRequest.mockReset();
        blockingReply({ status: 200, data: { status: true, result: [{ evaluations: [
            { eval_id: 'id-a', name: 'factual_accuracy', output_type: 'score', value: 0.8 },
            { eval_id: 'id-b', name: 'factual_accuracy', output_type: 'score', value: 0.2, failure: true },
            { eval_id: 'id-c', name: 'factual_accuracy', failure: true, value: null },
        ] }] } });
        const blocking = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
        expect(blocking.eval_results).toHaveLength(3);
        for (const row of blocking.eval_results) expect(row).not.toHaveProperty('error_code');

        mockRequest.mockReset();
        blockingReply({ status: 200, data: { status: false, result: 'BACKEND_REFUSAL_TEXT' } });
        const refused = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
        expect(refused).toStrictEqual({
            eval_results: [{ name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0 }],
            status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE', warnings: [],
        });
    });

    it.each([
        // An HTTP 200 is not a refusal status: its body code is not read.
        { kind: 'a status:false reply', reply: { status: 200, data: { status: false, result: 'BACKEND_REFUSAL_TEXT', error_code: 'INSUFFICIENT_CREDITS' } },
            errorCode: undefined },
        { kind: 'an HTTP 402 reply', reply: { status: 402, data: { status: false, result: 'BACKEND_REFUSAL_TEXT', error_code: 'INSUFFICIENT_CREDITS' } },
            errorCode: 'INSUFFICIENT_CREDITS' },
        // Only the top-level body is read: a code on its result is not.
        { kind: 'an HTTP 429 reply with the code on its result', reply: { status: 429, data: { status: false, result: { error_code: 'INSUFFICIENT_CREDITS' } } },
            errorCode: undefined },
    ])('reads the error_code of a blocking refusal: $kind', async ({ reply, errorCode }) => {
        blockingReply(reply);

        const result = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });

        expect(posts()).toHaveLength(1);
        expect(getCalls).toEqual([]);
        expect(result).toStrictEqual({
            eval_results: [{
                name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0,
                ...(errorCode === undefined ? {} : { error_code: errorCode }),
            }],
            status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE', warnings: [],
        });
        expect(JSON.stringify(result)).not.toContain('BACKEND_REFUSAL_TEXT');
    });

    it('carries the error_code of failed blocking rows and of refused async submissions', async () => {
        blockingReply({ status: 200, data: { status: true, result: [{ evaluations: [
            { eval_id: 'id-a', name: 'factual_accuracy', output_type: 'score', value: 0.2, failure: true, error_code: 'JUDGE_ERROR' },
            { eval_id: 'id-b', name: 'factual_accuracy', failure: true, value: null, denial: { code: 'FREE_TIER_LIMIT', error_code: 'INSUFFICIENT_CREDITS' } },
            { eval_id: 'id-c', name: 'factual_accuracy', output_type: 'score', value: 0.9, error_code: 'NOT_FAILED' },
        ] }] } });
        const blocking = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
        expect(blocking.eval_results[0]).toMatchObject({ eval_id: 'id-a', failure: true, reason: 'EVALUATION_FAILED', error_code: 'JUDGE_ERROR' });
        // A code nested in a denial is never read.
        expect(blocking.eval_results[1]).toEqual({
            output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0,
        });
        // Only a failed row carries a code.
        expect(blocking.eval_results[2]).toMatchObject({ eval_id: 'id-c', output: 0.9, failure: false });
        expect(blocking.eval_results[2]).not.toHaveProperty('error_code');

        mockRequest.mockReset();
        route({ status: false, result: 'BACKEND_REFUSAL_TEXT', error_code: 'INSUFFICIENT_CREDITS' }, {});
        const refused = await evaluator.evaluate('factual_accuracy', batchInputs);
        expect(getCalls).toEqual([]);
        // A 200 status:false submission is not a refusal status: no code.
        expect(refused.eval_results).toStrictEqual([{
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0,
        }]);

        mockRequest.mockReset();
        route({ status: true, result: [{ evaluations: [
            { name: 'factual_accuracy', error_code: 'INSUFFICIENT_CREDITS' }, { name: 'factual_accuracy', eval_id: 'id-b' },
        ] }] }, { 'id-b': [completed('id-b', 0.4)] });
        const partial = await evaluator.evaluate('factual_accuracy', batchInputs);
        expect(partial.eval_results[0]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0,
            error_code: 'INSUFFICIENT_CREDITS',
        });
        expect(partial.eval_results[1]).not.toHaveProperty('error_code');
    });

    it.each([
        ['a number', 42], ['an empty string', ''], ['null', null], ['an object', { code: 'X' }], ['an array', ['X']], ['a boolean', true],
    ])('ignores an error_code that is %s, leaving the row otherwise unchanged', async (_label, bad) => {
        route(ack(['id-a', 'id-b']), {
            'id-a': [failedWith('id-a', null, { error_code: bad, denial: { code: 'BACKEND_DENIAL_CODE', error_code: bad } })],
            'id-b': [{ status: 200, data: { status: true, result: { eval_status: 'failed', result: null, error_code: bad } } }],
        });
        const polled = await evaluator.evaluate('factual_accuracy', batchInputs);
        expect(polled.eval_results[0]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_FAILED', runtime: 0, eval_id: 'id-a', status_code: 402,
        });
        expect(polled.eval_results[1]).toEqual({
            name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_FAILED', runtime: 0, eval_id: 'id-b',
        });
        for (const row of polled.eval_results) expect(row).not.toHaveProperty('error_code');

        mockRequest.mockReset();
        blockingReply({ status: 402, data: { status: false, result: 'BACKEND_REFUSAL_TEXT', error_code: bad } });
        const refused = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
        expect(refused.eval_results).toStrictEqual([
            { name: 'factual_accuracy', output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0 },
        ]);

        mockRequest.mockReset();
        blockingReply({ status: 200, data: { status: true, result: [{ evaluations: [
            { eval_id: 'id-a', name: 'factual_accuracy', output_type: 'score', value: 0.2, failure: true, error_code: bad },
        ] }] } });
        const blocking = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
        expect(blocking.eval_results[0]).toMatchObject({ eval_id: 'id-a', failure: true, reason: 'EVALUATION_FAILED' });
        expect(blocking.eval_results[0]).not.toHaveProperty('error_code');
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

    // The error_code contract shared with the Python SDK: one fixture, a
    // verbatim copy of tests/fixtures/eval_error_code_contract.json. Every case
    // runs through evaluate() over the real transport (HttpClient.request over a
    // stub axios), so each response handler runs as it does in production.
    type ContractCase = {
        name: string;
        kind: 'refusal' | 'polled_failed' | 'blocking_row' | 'batch_denial' | 'refusal_200' | 'ack_refused';
        status?: number;
        body: unknown;
        expected_error_code: string | null;
    };
    const contractCases: ContractCase[] = JSON.parse(
        fs.readFileSync(path.join(__dirname, 'fixtures', 'eval_error_code_contract.json'), 'utf8'));
    const realTransport = (reply: (config: any) => { status: number; data: unknown }) => {
        const axiosRequest = jest.fn(async (config: any) => reply(config));
        const transport = Object.assign(Object.create(HttpClient.prototype), {
            _baseUrl: 'https://api.futureagi.com',
            _origin: new URL('https://api.futureagi.com').origin,
            _axiosInstance: { request: axiosRequest },
            _executor: new BoundedExecutor(1, 1),
            _defaultTimeout: 200, _defaultRetryAttempts: 3, _defaultRetryDelay: 1,
        });
        mockRequest.mockImplementation((config: any, handler?: any) =>
            HttpClient.prototype.request.call(transport as any, config, handler));
        return axiosRequest;
    };
    const expectCode = (row: unknown, expected: string | null) => {
        if (expected === null) expect(row).not.toHaveProperty('error_code');
        else expect(row).toHaveProperty('error_code', expected);
    };

    it('loads the shared contract fixture with every case kind', () => {
        expect(contractCases.length).toBeGreaterThan(0);
        expect(new Set(contractCases.map(c => c.kind)))
            .toEqual(new Set(['refusal', 'polled_failed', 'blocking_row', 'batch_denial', 'refusal_200', 'ack_refused']));
        for (const c of contractCases) {
            expect(typeof c.name).toBe('string');
            expect(c.expected_error_code === null || (typeof c.expected_error_code === 'string' && c.expected_error_code !== '')).toBe(true);
        }
    });

    it('keeps its contract fixture byte-identical to the Python copy', () => {
        const own = fs.readFileSync(path.join(__dirname, 'fixtures', 'eval_error_code_contract.json'));
        const python = fs.readFileSync(
            path.resolve(__dirname, '../../../../tests/fixtures/eval_error_code_contract.json'));
        expect(own.equals(python)).toBe(true);
    });

    it.each(contractCases)('follows the error_code contract: $name', async c => {
        const status = c.status ?? 200;
        if (c.kind === 'refusal' || c.kind === 'batch_denial') {
            // The same refusal to the default async submit and to a blocking request.
            const inputs = c.kind === 'batch_denial' ? batchInputs : singleInputs;
            for (const isAsync of [undefined, false]) {
                const sent = realTransport(() => ({ status, data: c.body }));
                const result = await evaluator.evaluate('factual_accuracy', inputs, isAsync === undefined ? {} : { isAsync });
                expect(sent).toHaveBeenCalledTimes(1);
                expect(sent.mock.calls[0][0].data.is_async).toBe(isAsync === undefined);
                expect(result.status).toBe('incomplete');
                expect(result.eval_results.length).toBeGreaterThan(0);
                // Every refused row carries the reply's top-level code, or none.
                for (const row of result.eval_results) {
                    expect(row).toMatchObject({ output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED' });
                    expectCode(row, c.expected_error_code);
                }
            }
        } else if (c.kind === 'polled_failed') {
            const sent = realTransport(config => config.method === HttpMethod.POST
                ? { status: 200, data: ack(['id-a']) } : { status, data: c.body });
            const result = await evaluator.evaluate('factual_accuracy', singleInputs);
            expect(sent.mock.calls.map(([config]) => config.method)).toEqual([HttpMethod.POST, HttpMethod.GET]);
            expect(result.eval_results).toHaveLength(1);
            expect(result.eval_results[0]).toMatchObject({ eval_id: 'id-a', output: null, failure: true, reason: 'EVALUATION_FAILED' });
            expectCode(result.eval_results[0], c.expected_error_code);
        } else if (c.kind === 'refusal_200') {
            // An HTTP 200 with status:false, to the default async submit and to a
            // blocking request: not a refusal status, so no row carries a code.
            for (const isAsync of [undefined, false]) {
                const sent = realTransport(() => ({ status, data: c.body }));
                const result = await evaluator.evaluate('factual_accuracy', singleInputs, isAsync === undefined ? {} : { isAsync });
                expect(sent).toHaveBeenCalledTimes(1);
                expect(sent.mock.calls[0][0].data.is_async).toBe(isAsync === undefined);
                expect(result.eval_results).toHaveLength(1);
                expect(result.eval_results[0]).toMatchObject({ output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED' });
                expectCode(result.eval_results[0], c.expected_error_code);
            }
        } else if (c.kind === 'ack_refused') {
            // The default async submission is acknowledged with one entry that has
            // no usable eval_id (absent or blank): never polled, keeps its own code.
            const sent = realTransport(() => ({ status, data: c.body }));
            const result = await evaluator.evaluate('factual_accuracy', singleInputs);
            expect(sent.mock.calls.map(([config]) => config.method)).toEqual([HttpMethod.POST]);
            expect(sent.mock.calls[0][0].data.is_async).toBe(true);
            expect(result.eval_results).toHaveLength(1);
            expect(result.eval_results[0]).toMatchObject({ output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID' });
            expect(result.eval_results[0]).not.toHaveProperty('eval_id');
            expectCode(result.eval_results[0], c.expected_error_code);
        } else {
            const sent = realTransport(() => ({ status, data: c.body }));
            const result = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });
            expect(sent).toHaveBeenCalledTimes(1);
            expect(result.eval_results).toHaveLength(1);
            expect(result.eval_results[0]).toMatchObject({ failure: true, reason: 'EVALUATION_FAILED' });
            expectCode(result.eval_results[0], c.expected_error_code);
        }
    });

    // Only a status of 400 or more refuses the async submission; any other
    // reply is the acknowledgement, read raw and polled.
    it.each([201])('reads an HTTP %i reply to the async submission as the acknowledgement', async status => {
        const done = completed('id-a', 0.4) as { status: number; data: unknown };
        const sent = realTransport(config => config.method === HttpMethod.POST
            ? { status, data: ack(['id-a']) } : done);

        const result = await evaluator.evaluate('factual_accuracy', singleInputs);

        expect(sent.mock.calls.map(([config]) => config.method)).toEqual([HttpMethod.POST, HttpMethod.GET]);
        expect(sent.mock.calls[0][0].data.is_async).toBe(true);
        expect(result.status).toBe('completed');
        expect(result.eval_results.map(row => [row?.eval_id, row?.output, row?.reason, row?.failure]))
            .toEqual([['id-a', 0.4, 'EVALUATION_COMPLETED', false]]);
    });

    // A 302 without Location over the configured HttpClient (real axios, a
    // loopback server): the client's own status setting delivers it to the
    // submit handler as the acknowledgement, and the acknowledged id is polled.
    it('reads an HTTP 302 reply without Location over the configured HttpClient as the acknowledgement', async () => {
        const evalPath = new URL(EVAL_URL).pathname;
        const received: { method: string | undefined; path: string; evalId: string | null; isAsync: unknown }[] = [];
        const server = http.createServer((req, res) => {
            const chunks: Buffer[] = [];
            req.on('data', (chunk: Buffer) => chunks.push(chunk));
            req.on('end', () => {
                const url = new URL(req.url ?? '/', 'http://127.0.0.1');
                const body: any = chunks.length > 0 ? JSON.parse(Buffer.concat(chunks).toString('utf8')) : undefined;
                const evalId = url.searchParams.get('eval_id');
                received.push({ method: req.method, path: url.pathname, evalId, isAsync: body?.is_async });
                const [code, data]: [number, unknown] = req.method === 'POST'
                    ? [302, ack(['id-a'])]
                    : evalId === 'id-a'
                        ? [200, (completed('id-a', 0.4) as { status: number; data: unknown }).data]
                        : [404, { status: false, result: 'unknown eval_id' }];
                res.writeHead(code, { 'Content-Type': 'application/json' });
                res.end(JSON.stringify(data));
            });
        });
        await new Promise<void>(resolve => server.listen(0, '127.0.0.1', () => resolve()));
        const loopback = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
        // HttpClient builds its own axios instance from its own settings; only
        // the module-wide axios stub is replaced, for this one construction.
        // Disable proxy discovery so a runner's HTTP(S)_PROXY never hijacks 127.0.0.1.
        const realAxios = jest.requireActual<typeof import('axios')>('axios').default;
        jest.spyOn(axios, 'create').mockImplementationOnce(config => realAxios.create({ ...config, proxy: false }));
        const client = new HttpClient({ baseUrl: loopback, timeout: 2_000, retryAttempts: 1 });
        const origin = new URL(EVAL_URL).origin;
        mockRequest.mockImplementation(async (config: any, handler?: any) => {
            const url = String(config.url);
            if (!url.startsWith(origin)) throw new Error(`unexpected request URL ${url}`);
            return client.request({ ...config, url: loopback + url.slice(origin.length) }, handler);
        });

        try {
            const result = await evaluator.evaluate('factual_accuracy', singleInputs);

            expect(received).toEqual([
                { method: 'POST', path: evalPath, evalId: null, isAsync: true },
                { method: 'GET', path: evalPath, evalId: 'id-a', isAsync: undefined },
            ]);
            expect(result.status).toBe('completed');
            expect(result.eval_results.map(row => [row?.eval_id, row?.output, row?.reason, row?.failure]))
                .toEqual([['id-a', 0.4, 'EVALUATION_COMPLETED', false]]);
        } finally {
            await client.close();
            const closed = new Promise<void>(resolve => server.close(() => resolve()));
            if (typeof (server as any).closeAllConnections === 'function') {
                (server as any).closeAllConnections();
            }
            await closed;
        }
    });

    it('keeps loopback requests off HTTP_PROXY and closes cleanly without closeAllConnections', async () => {
        const previousProxy = process.env.HTTP_PROXY;
        const previousNoProxy = process.env.NO_PROXY;
        process.env.HTTP_PROXY = 'http://127.0.0.1:1';
        delete process.env.NO_PROXY;

        const server = http.createServer((req, res) => {
            req.resume();
            res.writeHead(200, { 'Content-Type': 'application/json' });
            res.end(JSON.stringify({ ok: true }));
        });
        await new Promise<void>(resolve => server.listen(0, '127.0.0.1', () => resolve()));
        const loopback = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
        const realAxios = jest.requireActual<typeof import('axios')>('axios').default;
        jest.spyOn(axios, 'create').mockImplementationOnce(config => realAxios.create({ ...config, proxy: false }));
        const client = new HttpClient({ baseUrl: loopback, timeout: 2_000, retryAttempts: 1 });

        try {
            const response: any = await client.request({ method: HttpMethod.GET, url: `${loopback}/ping` });
            expect(response.status).toBe(200);
            expect(response.data).toEqual({ ok: true });
        } finally {
            if (previousProxy === undefined) delete process.env.HTTP_PROXY;
            else process.env.HTTP_PROXY = previousProxy;
            if (previousNoProxy === undefined) delete process.env.NO_PROXY;
            else process.env.NO_PROXY = previousNoProxy;
            await client.close();
            // Simulate Node 18.0/18.1 where closeAllConnections does not exist.
            const compatServer: any = Object.create(server);
            compatServer.closeAllConnections = undefined;
            const closed = new Promise<void>(resolve => server.close(() => resolve()));
            if (typeof compatServer.closeAllConnections === 'function') {
                compatServer.closeAllConnections();
            }
            await closed;
        }
    });

    it('refuses an HTTP 403 as InvalidAuthError, to the async submission and to a blocking request', async () => {
        for (const isAsync of [undefined, false]) {
            mockRequest.mockClear();
            const sent = realTransport(() => ({ status: 403, data: { status: false, result: 'Forbidden', error_code: 'FORBIDDEN' } }));

            const result = await evaluator.evaluate('factual_accuracy', singleInputs, isAsync === undefined ? {} : { isAsync });

            expect(sent).toHaveBeenCalledTimes(1);
            expect(sent.mock.calls[0][0].data.is_async).toBe(isAsync === undefined);
            const post = mockRequest.mock.calls.findIndex(call => call[0].method === HttpMethod.POST);
            expect(post).toBeGreaterThanOrEqual(0);
            await expect(mockRequest.mock.results[post].value).rejects.toBeInstanceOf(InvalidAuthError);
            // The refused row carries no code.
            expect(result.eval_results).toHaveLength(1);
            expect(result.eval_results[0]).toMatchObject({ output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED' });
            expect(result.eval_results[0]).not.toHaveProperty('error_code');
        }
    });

    it('never gives a blocking row the code of its failed parent group', async () => {
        realTransport(() => ({ status: 200, data: { status: true, result: [{
            failure: true, error_code: 'PARENT_CODE',
            evaluations: [{ name: 'factual_accuracy', output_type: 'score', value: 0.2 }],
        }] } }));

        const result = await evaluator.evaluate('factual_accuracy', singleInputs, { isAsync: false });

        expect(result.eval_results[0]).toMatchObject({ output: 0.2, failure: true, reason: 'EVALUATION_FAILED' });
        expect(result.eval_results[0]).not.toHaveProperty('error_code');
    });
});

describe('Evaluator.getExecution on an HTTP error', () => {
    const RETRY_DELAY_MS = 7;
    const notFound = {
        status: false, type: 'validation_error', code: 'invalid', detail: 'Evaluation not found.',
        message: 'Evaluation not found.', error: 'Evaluation not found.', result: 'Evaluation not found.',
    };

    // The real HttpClient.request retry loop (3 attempts, backoff from
    // RETRY_DELAY_MS) over a stub axios instance that gives `replies` in turn
    // and then repeats the last. A function reply builds a fresh response for
    // each request; a `reject` reply is the value the stub rejects with.
    type TransportReply =
        | { status: number; data: any; headers: Record<string, string> }
        | { reject: unknown }
        | (() => unknown);
    const withTransport = (...replies: TransportReply[]) => {
        let sent = 0;
        const axiosRequest = jest.fn(async (_config: any) => {
            const reply = replies[Math.min(sent++, replies.length - 1)];
            if (typeof reply === 'function') return reply();
            if ('reject' in reply) throw reply.reject;
            return reply;
        });
        const transport = Object.assign(Object.create(HttpClient.prototype), {
            _baseUrl: 'https://api.futureagi.com',
            _origin: new URL('https://api.futureagi.com').origin,
            _axiosInstance: { request: axiosRequest },
            _executor: new BoundedExecutor(1, 1),
            _defaultTimeout: 200, _defaultRetryAttempts: 3, _defaultRetryDelay: RETRY_DELAY_MS,
        });
        const client = new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture' });
        ((client as any).request as jest.Mock).mockReset().mockImplementation(
            (config: any, handler?: any) => HttpClient.prototype.request.call(transport as any, config, handler));
        return { client, axiosRequest, transport };
    };
    // The backoff delays the transport waited, in order.
    const backoffOf = async (run: () => Promise<unknown>) => {
        const timers = jest.spyOn(global, 'setTimeout');
        try {
            const error = await run().then(() => null, (rejected: any) => rejected);
            const delays = timers.mock.calls.map(call => call[1]).filter(ms => typeof ms === 'number' && ms > 0 && ms % RETRY_DELAY_MS === 0);
            return { error, delays };
        } finally {
            timers.mockRestore();
        }
    };

    it('reads the JSON not-found 400 exactly once and rejects with its status and content type', async () => {
        const { client, axiosRequest } = withTransport({ status: 400, data: notFound, headers: { 'content-type': 'application/json' } });

        const { error, delays } = await backoffOf(() => client.getExecution('id-a'));

        expect(axiosRequest).toHaveBeenCalledTimes(1);
        expect(axiosRequest.mock.calls[0]).toEqual([expect.objectContaining({ method: HttpMethod.GET, url: EVAL_URL, params: { eval_id: 'id-a' } })]);
        expect(delays).toEqual([]);
        expect(error).toBeInstanceOf(DatasetNotFoundError);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.message).toBe('EVALUATION_REQUEST_FAILED');
        expect(error.status).toBe(400);
        expect(error.contentType).toBe('application/json');
        expect(error.cause).toBeUndefined();
        expect(JSON.stringify(error)).not.toContain('Evaluation not found.');
    });

    it.each([
        { kind: 'non-JSON 400', status: 400, data: '<html><body>Bad Request</body></html>', type: 'text/html; charset=utf-8', contentType: 'text/html' },
        { kind: 'JSON 400 that is not the not-found error', status: 400, data: { status: false, message: 'Bad Request' }, type: 'application/json', contentType: 'application/json' },
        { kind: 'non-JSON 502', status: 502, data: '<html><body>Bad Request</body></html>', type: 'text/html', contentType: 'text/html' },
    ])('retries a $kind under the transport backoff, then rejects with its status and content type', async ({ status, data, type, contentType }) => {
        const { client, axiosRequest } = withTransport({ status, data, headers: { 'content-type': type } });

        const { error, delays } = await backoffOf(() => client.getExecution('id-a'));

        expect(axiosRequest).toHaveBeenCalledTimes(3);
        expect(delays).toEqual([RETRY_DELAY_MS, RETRY_DELAY_MS * 2]);
        expect(error).toBeInstanceOf(SDKException);
        expect(error).not.toBeInstanceOf(DatasetNotFoundError);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.message).toBe('EVALUATION_REQUEST_FAILED');
        expect(error.status).toBe(status);
        expect(error.contentType).toBe(contentType);
        expect(error.cause).toBeUndefined();
        expect(JSON.stringify(error)).not.toContain('Bad Request');
    });

    it.each([
        { status: 429, family: RateLimitError, code: 'RATE_LIMIT_EXCEEDED' },
        { status: 503, family: ServiceUnavailableError, code: 'SERVICE_UNAVAILABLE' },
        { status: 500, family: ServerError, code: 'SERVER_ERROR' },
        { status: 502, family: ServerError, code: 'SERVER_ERROR' },
        { status: 504, family: ServerError, code: 'SERVER_ERROR' },
    ])('retries a $status, then rejects in its existing error family with its status and content type', async ({ status, family, code }) => {
        const { client, axiosRequest } = withTransport({
            status, data: { status: false, message: 'PRIVATE_BODY_TEXT' }, headers: { 'content-type': 'application/json; charset=utf-8' },
        });

        const { error, delays } = await backoffOf(() => client.getExecution('id-a'));

        expect(axiosRequest).toHaveBeenCalledTimes(3);
        expect(delays).toEqual([RETRY_DELAY_MS, RETRY_DELAY_MS * 2]);
        expect(error).toBeInstanceOf(family);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.getErrorCode()).toBe(code);
        expect(error.message).toBe('EVALUATION_REQUEST_FAILED');
        expect(error.status).toBe(status);
        expect(error.contentType).toBe('application/json');
        expect(error.cause).toBeUndefined();
        expect(JSON.stringify(error)).not.toContain('PRIVATE_BODY_TEXT');
    });

    it.each([401, 403])('reads a %d exactly once and rejects with InvalidAuthError carrying its status and content type', async status => {
        const { client, axiosRequest } = withTransport({
            status, data: { detail: 'PRIVATE_BODY_TEXT' }, headers: { 'content-type': 'application/json' },
        });

        const { error, delays } = await backoffOf(() => client.getExecution('id-a'));

        expect(axiosRequest).toHaveBeenCalledTimes(1);
        expect(delays).toEqual([]);
        expect(error).toBeInstanceOf(InvalidAuthError);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.getErrorCode()).toBe('INVALID_FI_CLIENT_AUTHENTICATION');
        expect(error.message).toBe('EVALUATION_REQUEST_FAILED');
        expect(error.status).toBe(status);
        expect(error.contentType).toBe('application/json');
        expect(error.cause).toBeUndefined();
        expect(JSON.stringify(error)).not.toContain('PRIVATE_BODY_TEXT');
    });

    it('reads a 202 pending envelope once as a pending handle, without backoff', async () => {
        const { client, axiosRequest } = withTransport({
            status: 202,
            data: { status: true, result: { eval_status: 'pending', result: 'Evaluation is being processed.' } },
            headers: { 'content-type': 'application/json' },
        });
        let handle: any;

        const { error, delays } = await backoffOf(async () => { handle = await client.getExecution('id-a'); });

        expect(error).toBeNull();
        expect(axiosRequest).toHaveBeenCalledTimes(1);
        expect(delays).toEqual([]);
        expect(handle.id).toBe('id-a');
        expect(handle.status).toBe('pending');
    });

    it('retries a 404 for a newly submitted id and returns the execution once it reads', async () => {
        const { client, axiosRequest } = withTransport(
            { status: 404, data: '<html><body>Not Found</body></html>', headers: { 'content-type': 'text/html' } },
            { status: 200, data: (completed('id-a', 0.75) as { data: any }).data, headers: { 'content-type': 'application/json' } },
        );
        let handle: any;

        const { error, delays } = await backoffOf(async () => { handle = await client.getExecution('id-a'); });

        expect(error).toBeNull();
        expect(axiosRequest).toHaveBeenCalledTimes(2);
        expect(delays).toEqual([RETRY_DELAY_MS]);
        expect(handle.id).toBe('id-a');
        expect(handle.status).toBe('completed');
        expect(handle.result).toMatchObject({ eval_id: 'id-a', output: 0.75 });
    });

    it('classifies an Axios rejection carrying the JSON not-found 400 with the refresh handler and reads it once', async () => {
        const rejected = Object.assign(new AxiosError(), {
            response: { status: 400, data: notFound, headers: { 'content-type': 'application/json' } },
        });
        const { client, axiosRequest } = withTransport({ reject: rejected });

        const { error, delays } = await backoffOf(() => client.getExecution('id-a'));

        expect(axiosRequest).toHaveBeenCalledTimes(1);
        expect(delays).toEqual([]);
        expect(error).toBeInstanceOf(DatasetNotFoundError);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.getErrorCode()).toBe('EVALUATION_NOT_FOUND');
        expect(error.message).toBe('EVALUATION_REQUEST_FAILED');
        expect(error.status).toBe(400);
        expect(error.contentType).toBe('application/json');
        expect(JSON.stringify(error)).not.toContain('Evaluation not found.');
    });

    it('classifies an Axios rejection carrying a 502 with the refresh handler and retries it', async () => {
        const rejected = Object.assign(new AxiosError(), {
            response: { status: 502, data: '<html><body>PRIVATE_BODY_TEXT</body></html>', headers: { 'content-type': 'text/html' } },
        });
        const { client, axiosRequest } = withTransport({ reject: rejected });

        const { error, delays } = await backoffOf(() => client.getExecution('id-a'));

        expect(axiosRequest).toHaveBeenCalledTimes(3);
        expect(delays).toEqual([RETRY_DELAY_MS, RETRY_DELAY_MS * 2]);
        expect(error).toBeInstanceOf(ServerError);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.message).toBe('EVALUATION_REQUEST_FAILED');
        expect(error.status).toBe(502);
        expect(error.contentType).toBe('text/html');
        expect(JSON.stringify(error)).not.toContain('PRIVATE_BODY_TEXT');
    });

    it.each([
        { secondRead: 202, label: '202 (never accepts an HTTP error as a successful read)' },
        { secondRead: 401, label: '401 (never turns a retryable 502 into a terminal auth error)' },
        { secondRead: 'PRIVATE_STATUS_TEXT', label: 'private text (never leaks into the error)' },
    ])('reads response.status strictly once per attempt even if the second read returns $label', async ({ secondRead }) => {
        const readCounts: number[] = [];
        const changing = () => {
            let reads = 0;
            const index = readCounts.push(0) - 1;
            return {
                get status() {
                    reads += 1;
                    readCounts[index] = reads;
                    return reads === 1 ? 502 : secondRead;
                },
                data: { status: true, result: { eval_status: 'pending', result: 'should not be accepted' } },
                headers: { 'content-type': 'text/html' },
            };
        };
        const { client, axiosRequest } = withTransport(changing);

        const { error, delays } = await backoffOf(() => client.getExecution('id-a'));

        expect(axiosRequest).toHaveBeenCalledTimes(3);
        expect(delays).toEqual([RETRY_DELAY_MS, RETRY_DELAY_MS * 2]);
        expect(readCounts).toEqual([1, 1, 1]);
        expect(error).toBeInstanceOf(ServerError);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.status).toBe(502);
        expect(JSON.stringify(error)).not.toContain('PRIVATE_STATUS_TEXT');
    });

    it('preserves typed RateLimitError on rejected 429 responses outside execution refresh (list_evaluations)', async () => {
        const rejected = Object.assign(new AxiosError(), {
            response: { status: 429, data: { message: 'rate limited' }, headers: { 'content-type': 'application/json' } },
        });
        const { client, axiosRequest } = withTransport({ reject: rejected });

        const { error, delays } = await backoffOf(() => client.list_evaluations());

        expect(axiosRequest).toHaveBeenCalledTimes(3);
        expect(delays).toEqual([RETRY_DELAY_MS, RETRY_DELAY_MS * 2]);
        expect(error).toBeInstanceOf(RateLimitError);
        expect(error.getErrorCode()).toBe('RATE_LIMIT_EXCEEDED');
    });

    it('preserves typed ServiceUnavailableError on rejected 503 responses outside execution refresh (getTemplate)', async () => {
        const rejected = Object.assign(new AxiosError(), {
            response: { status: 503, data: { message: 'service unavailable' }, headers: { 'content-type': 'application/json' } },
        });
        const { axiosRequest, transport } = withTransport({ reject: rejected });
        const manager = new EvalTemplateManager({ fiApiKey: 'fixture', fiSecretKey: 'fixture' });
        jest.spyOn(manager as any, 'request').mockImplementation(
            (config: any, handler?: any) => HttpClient.prototype.request.call(transport as any, config, handler));

        const { error, delays } = await backoffOf(() => manager.getTemplate('tpl-1'));

        expect(axiosRequest).toHaveBeenCalledTimes(3);
        expect(delays).toEqual([RETRY_DELAY_MS, RETRY_DELAY_MS * 2]);
        expect(error).toBeInstanceOf(ServiceUnavailableError);
        expect(error.getErrorCode()).toBe('SERVICE_UNAVAILABLE');
    });

    it('narrows only refresh HTTP errors with isEvaluationHttpError', () => {
        expect(isEvaluationHttpError(new Error('plain'))).toBe(false);
        expect(isEvaluationHttpError(new ServerError('not from refresh'))).toBe(false);
        expect(isEvaluationHttpError(null)).toBe(false);
        expect(isEvaluationHttpError({ status: 502, contentType: 'text/html' })).toBe(false);
    });

    it('validates one read of a rejected error\'s status and content type before copying them', async () => {
        const { client } = withTransport({ status: 418, data: '', headers: { 'content-type': 'text/plain' } });
        const { error: transportError } = await backoffOf(() => client.getExecution('id-a'));
        // An error of the same class whose getters give text on their first read.
        const faulty = Object.create(Object.getPrototypeOf(transportError));
        for (const [key, later] of [['status', 502], ['contentType', 'text/html']] as const) {
            let reads = 0;
            Object.defineProperty(faulty, key, {
                get: () => (reads++ === 0 ? 'PRIVATE_METADATA_TEXT' : later), enumerable: true,
            });
        }
        ((client as any).request as jest.Mock).mockReset().mockRejectedValue(faulty);

        const error = await client.getExecution('id-a').then(() => null, (rejected: any) => rejected);

        expect(error).not.toBe(faulty);
        expect(isEvaluationHttpError(error)).toBe(true);
        expect(error.message).toBe('EVALUATION_REQUEST_FAILED');
        expect(error.status).toBeNull();
        expect(error.contentType).toBeNull();
        expect(JSON.stringify(error)).not.toContain('PRIVATE_METADATA_TEXT');
    });
});
