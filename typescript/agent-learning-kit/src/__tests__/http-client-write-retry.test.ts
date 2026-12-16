import http from 'http';
import { AddressInfo } from 'net';
import { AxiosError } from 'axios';
import { APIKeyAuth, HttpClient, ResponseHandler } from '../core/auth.js';
import { ServerError, UnsafeRedirectError } from '../core/errors.js';
import { HttpMethod } from '../core/types.js';
import { Evaluator } from '../evaluator.js';

jest.mock('../core/cloudRegistry.js', () => ({ mapInputsToBackend: jest.fn(async (_name, inputs) => inputs) }));

const BASE = 'https://fixture.invalid';

function stubbedClient(): { client: HttpClient; send: jest.Mock } {
    const client = new HttpClient({ baseUrl: BASE, retryAttempts: 3, retryDelay: 1 });
    const send = jest.fn();
    (client as any)._axiosInstance.request = send;
    return { client, send };
}

function reply(status: number): any {
    return { status, statusText: '', data: { detail: `fixture ${status}` }, headers: {}, config: {} };
}

function call(client: HttpClient, method: HttpMethod) {
    return client.request({ method, url: `${BASE}/fixture`, json: { a: 1 } });
}

describe('HttpClient never re-sends a write that may have reached the server', () => {
    test('POST on 504 is sent once and surfaces the server error', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValue(reply(504));
        await expect(call(client, HttpMethod.POST)).rejects.toBeInstanceOf(ServerError);
        expect(send).toHaveBeenCalledTimes(1);
    });

    test.each(['ECONNABORTED', 'ETIMEDOUT'])('POST on timeout (%s) is sent once', async code => {
        const { client, send } = stubbedClient();
        send.mockRejectedValue(new AxiosError('timeout of 10ms exceeded', code));
        await expect(call(client, HttpMethod.POST)).rejects.toThrow('timeout');
        expect(send).toHaveBeenCalledTimes(1);
    });

    test('POST on ECONNRESET after send is sent once', async () => {
        const { client, send } = stubbedClient();
        send.mockRejectedValue(new AxiosError('socket hang up', 'ECONNRESET'));
        await expect(call(client, HttpMethod.POST)).rejects.toThrow('socket hang up');
        expect(send).toHaveBeenCalledTimes(1);
    });

    test.each(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN'])('POST on %s (nothing sent) is retried', async code => {
        const { client, send } = stubbedClient();
        send.mockRejectedValueOnce(new AxiosError(`connect ${code}`, code)).mockResolvedValueOnce(reply(200));
        await expect(call(client, HttpMethod.POST)).resolves.toMatchObject({ status: 200 });
        expect(send).toHaveBeenCalledTimes(2);
    });

    test('POST whose not-sent code is only on the cause is retried', async () => {
        const { client, send } = stubbedClient();
        const error = new AxiosError('connect failed', 'ERR_NETWORK');
        (error as any).cause = Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED' });
        send.mockRejectedValueOnce(error).mockResolvedValueOnce(reply(200));
        await expect(call(client, HttpMethod.POST)).resolves.toMatchObject({ status: 200 });
        expect(send).toHaveBeenCalledTimes(2);
    });

    test.each([307, 308])('POST on %d is sent once with redirects off and rejects', async status => {
        const { client, send } = stubbedClient();
        send.mockResolvedValue(reply(status));
        await expect(call(client, HttpMethod.POST)).rejects.toThrow(`HTTP ${status}`);
        expect(send).toHaveBeenCalledTimes(1);
        expect(send.mock.calls[0][0].maxRedirects).toBe(0);
    });

    test.each([
        [HttpMethod.POST, 429],
        [HttpMethod.POST, 503],
        [HttpMethod.PATCH, 429],
        [HttpMethod.PATCH, 503],
    ])('%s answered %d is sent once and rejects', async (method, status) => {
        const { client, send } = stubbedClient();
        send.mockResolvedValue(reply(status));
        await expect(call(client, method)).rejects.toThrow();
        expect(send).toHaveBeenCalledTimes(1);
    });

    test('POST answered 2xx whose response handler fails is sent once', async () => {
        class FailingHandler extends ResponseHandler {
            static _parseSuccess(): never {
                throw new Error('fixture parse failure');
            }
        }
        const { client, send } = stubbedClient();
        send.mockResolvedValue(reply(200));
        await expect(
            client.request({ method: HttpMethod.POST, url: `${BASE}/fixture`, json: { a: 1 } }, FailingHandler)
        ).rejects.toThrow('fixture parse failure');
        expect(send).toHaveBeenCalledTimes(1);
    });

    test('PATCH on 500 is sent once with redirects off', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValue(reply(500));
        await expect(call(client, HttpMethod.PATCH)).rejects.toBeInstanceOf(ServerError);
        expect(send).toHaveBeenCalledTimes(1);
        expect(send.mock.calls[0][0].maxRedirects).toBe(0);
    });

    test('lowercase write method is still treated as a write', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValue(reply(504));
        await expect(client.request({ method: 'post' as any, url: `${BASE}/fixture` })).rejects.toBeInstanceOf(ServerError);
        expect(send).toHaveBeenCalledTimes(1);
    });

    test('GET on 504 is retried up to the budget and still follows a same-origin redirect', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValueOnce({ ...reply(302), headers: { location: '/moved' } }).mockResolvedValue(reply(504));
        await expect(call(client, HttpMethod.GET)).rejects.toBeInstanceOf(ServerError);
        // Attempt 1: 302 then the followed hop (504); attempts 2 and 3 restart at the original URL.
        expect(send).toHaveBeenCalledTimes(4);
        expect(send.mock.calls.map(args => args[0].url)).toEqual([
            `${BASE}/fixture`, `${BASE}/moved`, `${BASE}/fixture`, `${BASE}/fixture`,
        ]);
    });

    test('the axios instance pins the http adapter and never follows redirects itself', () => {
        const client = new HttpClient({ baseUrl: BASE });
        const defaults = (client as any)._axiosInstance.defaults;
        expect(defaults.adapter).toBe('http');
        expect(defaults.maxRedirects).toBe(0);
    });

    test.each([HttpMethod.PUT, HttpMethod.DELETE])('%s on ECONNRESET keeps its retries', async method => {
        const { client, send } = stubbedClient();
        send.mockRejectedValueOnce(new AxiosError('socket hang up', 'ECONNRESET')).mockResolvedValueOnce(reply(200));
        await expect(call(client, method)).resolves.toMatchObject({ status: 200 });
        expect(send).toHaveBeenCalledTimes(2);
    });

    test('evaluate turns a single-send 504 into an incomplete result', async () => {
        const evaluator = new Evaluator({ fiApiKey: 'fixture', fiSecretKey: 'fixture', fiBaseUrl: BASE, retryDelay: 1 } as any);
        const send = jest.fn().mockResolvedValue(reply(504));
        (evaluator as any)._axiosInstance.request = send;
        const result = await evaluator.evaluate('fixture', { output: 'x' });
        expect(send).toHaveBeenCalledTimes(1);
        expect((result as any).status).toBe('incomplete');
        expect(result.eval_results[0]?.reason).toBe('EVALUATION_REQUEST_FAILED');
    });
});

describe('HttpClient write redirects against a loopback server', () => {
    let server: http.Server;
    let base: string;
    const hits: Record<string, number> = {};

    beforeAll(async () => {
        server = http.createServer((req, res) => {
            const path = (req.url || '').split('?')[0];
            hits[path] = (hits[path] || 0) + 1;
            req.resume();
            req.on('end', () => {
                if (path === '/start') {
                    res.writeHead(307, { Location: '/target', 'Content-Type': 'application/json' });
                    res.end('{}');
                } else {
                    res.writeHead(200, { 'Content-Type': 'application/json' });
                    res.end('{"ok":true}');
                }
            });
        });
        await new Promise<void>(resolve => server.listen(0, '127.0.0.1', () => resolve()));
        base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    });

    afterAll(async () => {
        const closing = new Promise<void>(resolve => server.close(() => resolve()));
        (server as any).closeAllConnections?.();
        await closing;
    });

    beforeEach(() => {
        for (const key of Object.keys(hits)) delete hits[key];
    });

    function loopbackClient(): HttpClient {
        const client = new HttpClient({ baseUrl: base, retryAttempts: 3, retryDelay: 1 });
        (client as any)._axiosInstance.defaults.proxy = false;
        return client;
    }

    test('POST on 307 is sent once, not followed, and rejects', async () => {
        const client = loopbackClient();
        await expect(client.request({ method: HttpMethod.POST, url: `${base}/start`, json: { a: 1 } })).rejects.toThrow('HTTP 307');
        expect(hits['/start']).toBe(1);
        expect(hits['/target']).toBeUndefined();
        await client.close();
    });

    test('GET on 307 still follows the redirect', async () => {
        const client = loopbackClient();
        await expect(client.request({ method: HttpMethod.GET, url: `${base}/start` })).resolves.toMatchObject({ status: 200 });
        expect(hits['/start']).toBe(1);
        expect(hits['/target']).toBe(1);
        await client.close();
    });
});

describe('HttpClient redirects stay on the client origin', () => {
    let origin: http.Server;
    let other: http.Server;
    let originBase: string;
    let otherBase: string;
    const hits: Record<string, number> = {};
    const methods: Record<string, string[]> = {};
    const bodies: Record<string, string[]> = {};
    const apiKeysSeen: Array<string | undefined> = [];
    let otherHits = 0;

    beforeAll(async () => {
        origin = http.createServer((req, res) => {
            const path = (req.url || '').split('?')[0];
            hits[path] = (hits[path] || 0) + 1;
            (methods[path] = methods[path] || []).push(req.method || '');
            apiKeysSeen.push(req.headers['x-api-key'] as string | undefined);
            const chunks: Buffer[] = [];
            req.on('data', chunk => chunks.push(chunk));
            req.on('end', () => {
                (bodies[path] = bodies[path] || []).push(Buffer.concat(chunks).toString());
                // otherBase is read here, after both servers are listening. The
                // cross-origin target carries userinfo, a path and a query that
                // must never appear in the error.
                const redirects: Record<string, [number, string]> = {
                    '/to-other': [302, `${otherBase.replace('http://', 'http://user:pw@')}/landing?token=fixture-token`],
                    '/same': [302, '/landing'],
                    '/same-307': [307, '/landing'],
                    '/see-other': [303, '/landing'],
                    '/loop': [302, '/loop'],
                    '/bad-location': [302, 'http://[invalid'],
                };
                const redirect = redirects[path];
                if (redirect) {
                    res.writeHead(redirect[0], { Location: redirect[1], 'Content-Type': 'application/json' });
                    res.end('{}');
                } else {
                    res.writeHead(200, { 'Content-Type': 'application/json' });
                    res.end('{"ok":true}');
                }
            });
        });
        other = http.createServer((req, res) => {
            otherHits += 1;
            req.resume();
            req.on('end', () => {
                res.writeHead(200, { 'Content-Type': 'application/json' });
                res.end('{"ok":true}');
            });
        });
        await new Promise<void>(resolve => origin.listen(0, '127.0.0.1', () => resolve()));
        await new Promise<void>(resolve => other.listen(0, '127.0.0.1', () => resolve()));
        originBase = `http://127.0.0.1:${(origin.address() as AddressInfo).port}`;
        otherBase = `http://127.0.0.1:${(other.address() as AddressInfo).port}`;
    });

    afterAll(async () => {
        for (const server of [origin, other]) {
            const closing = new Promise<void>(resolve => server.close(() => resolve()));
            (server as any).closeAllConnections?.();
            await closing;
        }
    });

    beforeEach(() => {
        for (const key of Object.keys(hits)) delete hits[key];
        for (const key of Object.keys(methods)) delete methods[key];
        for (const key of Object.keys(bodies)) delete bodies[key];
        apiKeysSeen.length = 0;
        otherHits = 0;
    });

    function originClient(): HttpClient {
        const client = new HttpClient({ baseUrl: originBase, retryAttempts: 3, retryDelay: 1 });
        (client as any)._axiosInstance.defaults.proxy = false;
        return client;
    }

    test('GET redirected to another origin is not followed and rejects naming only the target origin', async () => {
        const client = originClient();
        const error = await client.request({ method: HttpMethod.GET, url: `${originBase}/to-other` }).catch(e => e);
        expect(error).toBeInstanceOf(UnsafeRedirectError);
        expect(error.location).toBe(otherBase);
        expect(error.message).toContain(otherBase);
        expect(error.message).toContain('API keys');
        for (const part of ['/landing', 'token', 'user:pw']) expect(error.message).not.toContain(part);
        expect(otherHits).toBe(0);
        expect(hits['/to-other']).toBe(1);
        await client.close();
    });

    test('PUT with a body on a same-origin 303 is followed as a GET without the body', async () => {
        const client = originClient();
        await expect(
            client.request({ method: HttpMethod.PUT, url: `${originBase}/see-other`, json: { a: 1 } })
        ).resolves.toMatchObject({ status: 200 });
        expect(methods['/see-other']).toEqual(['PUT']);
        expect(bodies['/see-other']).toEqual(['{"a":1}']);
        expect(methods['/landing']).toEqual(['GET']);
        expect(bodies['/landing']).toEqual(['']);
        await client.close();
    });

    test('a same-origin redirect loop stops after 5 redirects and is not retried', async () => {
        const client = originClient();
        const error = await client.request({ method: HttpMethod.GET, url: `${originBase}/loop` }).catch(e => e);
        expect(error).toBeInstanceOf(UnsafeRedirectError);
        expect(error.message).toContain('more than 5 redirects');
        expect(hits['/loop']).toBe(6);
        await client.close();
    });

    test('an invalid Location is refused without echoing it and is not retried', async () => {
        const client = originClient();
        const error = await client.request({ method: HttpMethod.GET, url: `${originBase}/bad-location` }).catch(e => e);
        expect(error).toBeInstanceOf(UnsafeRedirectError);
        expect(error.location).toBeNull();
        expect(error.message).not.toContain('[invalid');
        expect(hits['/bad-location']).toBe(1);
        await client.close();
    });

    test('GET redirected on the same origin is still followed', async () => {
        const client = originClient();
        await expect(client.request({ method: HttpMethod.GET, url: `${originBase}/same` })).resolves.toMatchObject({
            status: 200,
        });
        expect(hits['/same']).toBe(1);
        expect(hits['/landing']).toBe(1);
        expect(otherHits).toBe(0);
        await client.close();
    });

    test('PUT with a body on a same-origin 307 is sent once, not followed, and rejects', async () => {
        const client = originClient();
        await expect(
            client.request({ method: HttpMethod.PUT, url: `${originBase}/same-307`, json: { a: 1 } })
        ).rejects.toBeInstanceOf(UnsafeRedirectError);
        expect(hits['/same-307']).toBe(1);
        expect(hits['/landing']).toBeUndefined();
        await client.close();
    });

    test('DELETE without a body on a same-origin 307 is followed as a DELETE', async () => {
        const client = originClient();
        await expect(
            client.request({ method: HttpMethod.DELETE, url: `${originBase}/same-307` })
        ).resolves.toMatchObject({ status: 200 });
        expect(hits['/same-307']).toBe(1);
        expect(methods['/landing']).toEqual(['DELETE']);
        await client.close();
    });

    test('APIKeyAuth client redirected to another origin sends nothing there', async () => {
        const client = new APIKeyAuth({
            fiApiKey: 'fixture-api-key',
            fiSecretKey: 'fixture-secret-key',
            fiBaseUrl: originBase,
            retryAttempts: 3,
            retryDelay: 1,
        });
        (client as any)._axiosInstance.defaults.proxy = false;
        await expect(client.request({ method: HttpMethod.GET, url: `${originBase}/to-other` })).rejects.toBeInstanceOf(
            UnsafeRedirectError
        );
        expect(apiKeysSeen).toEqual(['fixture-api-key']);
        expect(otherHits).toBe(0);
        await client.close();
    });
});

describe('HttpClient redirect origin check on stubbed replies', () => {
    test('https to http downgrade on the same host is refused and sent once', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValue({ ...reply(302), headers: { location: 'http://fixture.invalid/fixture' } });
        await expect(call(client, HttpMethod.GET)).rejects.toBeInstanceOf(UnsafeRedirectError);
        expect(send).toHaveBeenCalledTimes(1);
    });

    test('same-origin hop drops params and a retry restarts from the original config', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValueOnce({ ...reply(302), headers: { location: '/next?page=2' } })
            .mockResolvedValueOnce(reply(504))
            .mockResolvedValueOnce(reply(200));
        await expect(
            client.request({ method: HttpMethod.GET, url: `${BASE}/fixture`, params: { page: 1 } })
        ).resolves.toMatchObject({ status: 200 });
        expect(send).toHaveBeenCalledTimes(3);
        expect(send.mock.calls[0][0]).toMatchObject({ url: `${BASE}/fixture`, params: { page: 1 } });
        expect(send.mock.calls[1][0]).toMatchObject({ url: `${BASE}/next?page=2`, params: undefined });
        expect(send.mock.calls[2][0]).toMatchObject({ url: `${BASE}/fixture`, params: { page: 1 } });
    });

    test('303 after a PUT is re-issued as a GET with no body and no Content-Type', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValueOnce({ ...reply(303), headers: { location: '/result' } }).mockResolvedValueOnce(reply(200));
        await expect(
            client.request({
                method: HttpMethod.PUT,
                url: `${BASE}/fixture`,
                json: { a: 1 },
                headers: { 'Content-Type': 'application/json', 'X-Fixture': 'kept' },
            })
        ).resolves.toMatchObject({ status: 200 });
        expect(send).toHaveBeenCalledTimes(2);
        expect(send.mock.calls[1][0]).toMatchObject({ method: 'GET', url: `${BASE}/result`, data: undefined });
        expect(send.mock.calls[1][0].headers).toEqual({ 'X-Fixture': 'kept' });
    });
});
