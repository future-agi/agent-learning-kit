import http from 'http';
import { AddressInfo } from 'net';
import { AxiosError } from 'axios';
import { HttpClient, ResponseHandler } from '../core/auth.js';
import { ServerError } from '../core/errors.js';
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

    test('GET on 504 is retried up to the budget and keeps redirects', async () => {
        const { client, send } = stubbedClient();
        send.mockResolvedValue(reply(504));
        await expect(call(client, HttpMethod.GET)).rejects.toBeInstanceOf(ServerError);
        expect(send).toHaveBeenCalledTimes(3);
        expect(send.mock.calls[0][0].maxRedirects).toBeUndefined();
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
