import axios from 'axios';
import { __clearRegistryCache, loadRegistry, mapInputsToBackend, mapInputsToBackendSync } from '../core/cloudRegistry.js';
import { Evaluator } from '../evaluator.js';

jest.mock('axios');
const get = axios.get as jest.Mock;
const opts = { baseUrl: 'https://fixture.invalid', apiKey: 'fixture-key', secretKey: 'fixture-secret' };
const registry = [{ name: 'fixture', config: { required_keys: ['output'] } }];
let previousSwitch: string | undefined;
beforeEach(() => {
    previousSwitch = process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
    delete process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
    __clearRegistryCache();
    // The registry fetches through a private axios.create() instance.
    (axios.create as jest.Mock).mockReturnValue(axios);
    get.mockReset().mockResolvedValue({ data: { result: registry } });
});
afterEach(() => {
    if (previousSwitch === undefined) delete process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
    else process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY = previousSwitch;
    jest.restoreAllMocks();
});

describe('W04 registry fail-closed', () => {
    test('FO-06 transport/loader failure rejects without leaking', async () => {
        const log = jest.spyOn(console, 'warn').mockImplementation(() => {});
        get.mockRejectedValue(new Error('PRIVATE_SENTINEL'));
        await expect(mapInputsToBackend('fixture', { output: 'x' }, opts)).rejects.toThrow('REGISTRY_UNAVAILABLE');
        expect(JSON.stringify(log.mock.calls)).not.toContain('PRIVATE_SENTINEL');
    });
    test.each([
        null, {}, { result: {} }, { result: [] }, { status: false, result: registry },
        { result: [{ name: '' }] }, { result: [{ config: { required_keys: ['output'] } }] },
        { result: [...registry, ...registry] },
    ])('FO-06 malformed registry %p rejects', async data => {
        get.mockResolvedValue({ data });
        await expect(loadRegistry(opts)).rejects.toThrow('REGISTRY_INVALID');
    });
    // The backend returns some templates (deterministic_evals,
    // custom_code_evaluation) without config.required_keys. Those templates
    // fail on use; every other template stays usable.
    const unusable = [
        { name: 'no_config' },
        { name: 'no_required_keys', config: {} },
        { name: 'null_required_keys', config: { required_keys: null } },
        { name: 'empty_required_keys', config: { required_keys: [] } },
        { name: 'non_string_key', config: { required_keys: ['output', 3] } },
        { name: 'blank_key', config: { required_keys: [' '] } },
    ];
    test('R5-R01 a template without usable required_keys does not invalidate the registry', async () => {
        get.mockResolvedValue({ data: { result: [...unusable, ...registry] } });
        const loaded = await loadRegistry(opts);
        expect(Object.keys(loaded).sort()).toEqual([...unusable.map(t => t.name), 'fixture'].sort());
        await expect(mapInputsToBackend('fixture', { response: 'x' }, opts)).resolves.toEqual({ output: 'x' });
        expect(get).toHaveBeenCalledTimes(1);
    });
    test.each(unusable.map(t => t.name))('R5-R02 using template %s rejects without a request', async name => {
        get.mockResolvedValue({ data: { result: [...unusable, ...registry] } });
        await expect(mapInputsToBackend(name, { output: 'x' }, opts)).rejects.toThrow('REGISTRY_INVALID');
        const publicOpts = { baseUrl: opts.baseUrl, apiKey: 'public-fixture' };
        await loadRegistry(publicOpts);
        expect(() => mapInputsToBackendSync(name, { output: 'x' }, publicOpts.baseUrl, publicOpts.apiKey)).toThrow('REGISTRY_INVALID');
        expect(() => mapInputsToBackendSync('fixture', { response: 'x' }, publicOpts.baseUrl, publicOpts.apiKey)).not.toThrow();
    });
    test('R5-R03 evaluator runs a valid template and refuses an unusable one beside it', async () => {
        get.mockResolvedValue({ data: { result: [...unusable, ...registry] } });
        const evaluator = new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture', fiBaseUrl: opts.baseUrl });
        const request = jest.spyOn(evaluator, 'request').mockResolvedValue({ eval_results: [{ output: 1 }] });
        await expect(evaluator.evaluate('no_required_keys', { output: 'x' })).rejects.toThrow('REGISTRY_INVALID');
        expect(request).not.toHaveBeenCalled();
        expect((await evaluator.evaluate('fixture', { response: 'x' }, { isAsync: false })).eval_results[0]?.output).toBe(1);
        expect(request).toHaveBeenCalledTimes(1);
        expect(JSON.stringify(request.mock.calls[0])).toContain('"inputs":{"output":["x"]}');
    });
    test('FO-06 unknown name rejects', async () => {
        await expect(mapInputsToBackend('unknown', { output: 'x' }, opts)).rejects.toThrow('TEMPLATE_UNKNOWN');
    });
    test('FO-06 failed alias resolution rejects', async () => {
        await expect(mapInputsToBackend('fixture', { unrelated: 'x' }, opts)).rejects.toThrow('REQUIRED_INPUT_MISSING');
    });
    test('FO-06 synchronous cache miss rejects', () => {
        expect(() => mapInputsToBackendSync('fixture', { output: 'x' }, opts.baseUrl, opts.apiKey)).toThrow('REGISTRY_NOT_LOADED');
    });
    test('FO-06 complete credential identity isolates registry caches', async () => {
        await loadRegistry({ ...opts, apiKey: 'same-prefix-first' });
        await loadRegistry({ ...opts, apiKey: 'same-prefix-second' });
        await loadRegistry({ ...opts, apiKey: 'same-prefix-second', secretKey: 'other-fixture-secret' });
        expect(get).toHaveBeenCalledTimes(3);
    });
    test('FO-07 disable switch is explicit rejection, including warm cache', async () => {
        await loadRegistry(opts);
        process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY = '1';
        await expect(mapInputsToBackend('fixture', { output: 'x' }, opts)).rejects.toThrow('REGISTRY_DISABLED');
        expect(() => mapInputsToBackendSync('fixture', { output: 'x' }, opts.baseUrl, opts.apiKey)).toThrow('REGISTRY_DISABLED');
    });
    test('FO-06 evaluator cannot submit unmapped data after registry failure', async () => {
        get.mockRejectedValue(new Error('PRIVATE_SENTINEL'));
        jest.spyOn(console, 'warn').mockImplementation(() => {});
        const evaluator = new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture', fiBaseUrl: opts.baseUrl });
        const request = jest.spyOn(evaluator, 'request').mockResolvedValue({ eval_results: [{ output: 1 }] });
        await expect(evaluator.evaluate('fixture', { output: 'x' })).rejects.toThrow('REGISTRY_UNAVAILABLE');
        expect(request).not.toHaveBeenCalled();
    });
    test('R2-R01 boxed template names reject rather than coerce cache keys', async () => {
        await expect(mapInputsToBackend(new String('fixture') as any, { output: 'x' }, opts)).rejects.toThrow('TEMPLATE_UNKNOWN');
    });
    test('R2-R02 required-key iterator is snapshotted once and reused from cache', async () => {
        const keys = (function* () { yield 'output'; })();
        get.mockResolvedValue({ data: { result: [{ name: 'fixture', config: { required_keys: keys } }] } });
        await expect(mapInputsToBackend('fixture', { response: 'x' }, opts)).resolves.toEqual({ output: 'x' });
        await expect(mapInputsToBackend('fixture', { response: 'y' }, opts)).resolves.toEqual({ output: 'y' });
        expect(get).toHaveBeenCalledTimes(1);
    });
    test('R2-R03 authenticated cache cannot be borrowed by secretless synchronous mapping', async () => {
        await loadRegistry(opts);
        expect(() => mapInputsToBackendSync('fixture', { output: 'x' }, opts.baseUrl, opts.apiKey)).toThrow('REGISTRY_NOT_LOADED');
    });
    test('FO-06 genuine mapped PASS control and secretless synchronous cache', async () => {
        expect(await mapInputsToBackend('fixture', { response: 'x' }, opts)).toEqual({ output: 'x' });
        const publicOpts = { baseUrl: opts.baseUrl, apiKey: 'public-fixture' };
        await loadRegistry(publicOpts);
        expect(mapInputsToBackendSync('fixture', { response: 'x' }, publicOpts.baseUrl, publicOpts.apiKey)).toEqual({ output: 'x' });
    });
});
