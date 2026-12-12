import http from 'http';
import { AddressInfo } from 'net';
import axios from 'axios';
import { __clearRegistryCache, loadRegistry } from '../core/cloudRegistry.js';

const REGISTRY_PATH = '/sdk/api/v1/get-evals/';
const REGISTRY_BODY = JSON.stringify({ status: true, result: [{ name: 'fixture', config: { required_keys: ['output'] } }] });

describe('registry fetch redirects stay on the client origin', () => {
    let origin: http.Server;
    let other: http.Server;
    let originBase: string;
    let otherBase: string;
    const hits: Record<string, number> = {};
    const apiKeysSeen: Array<string | undefined> = [];
    let otherHits = 0;
    let previousSwitch: string | undefined;
    let previousProxy: any;

    beforeAll(async () => {
        previousSwitch = process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
        delete process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
        previousProxy = axios.defaults.proxy;
        axios.defaults.proxy = false;
        origin = http.createServer((req, res) => {
            const path = (req.url || '').split('?')[0];
            hits[path] = (hits[path] || 0) + 1;
            apiKeysSeen.push(req.headers['x-api-key'] as string | undefined);
            req.resume();
            req.on('end', () => {
                // otherBase is read here, after both servers are listening.
                if (path === `/cross${REGISTRY_PATH}`) {
                    res.writeHead(302, { Location: `${otherBase}${REGISTRY_PATH}` });
                    res.end();
                } else if (path === `/loop${REGISTRY_PATH}`) {
                    res.writeHead(302, { Location: `/loop${REGISTRY_PATH}` });
                    res.end();
                } else if (path === `/same${REGISTRY_PATH}`) {
                    res.writeHead(302, { Location: `/final${REGISTRY_PATH}` });
                    res.end();
                } else {
                    res.writeHead(200, { 'Content-Type': 'application/json' });
                    res.end(REGISTRY_BODY);
                }
            });
        });
        other = http.createServer((req, res) => {
            otherHits += 1;
            req.resume();
            req.on('end', () => {
                res.writeHead(200, { 'Content-Type': 'application/json' });
                res.end(REGISTRY_BODY);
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
        axios.defaults.proxy = previousProxy;
        if (previousSwitch === undefined) delete process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY;
        else process.env.AGENT_LEARNING_DISABLE_CLOUD_REGISTRY = previousSwitch;
    });

    beforeEach(() => {
        __clearRegistryCache();
        for (const key of Object.keys(hits)) delete hits[key];
        apiKeysSeen.length = 0;
        otherHits = 0;
    });

    const keys = { apiKey: 'fixture-api-key', secretKey: 'fixture-secret-key' };

    test('cross-origin redirect is not followed, sends nothing to the other server, and rejects with the fixed code', async () => {
        const error = await loadRegistry({ baseUrl: `${originBase}/cross`, ...keys }).catch(e => e);
        expect(error).toBeInstanceOf(Error);
        expect(error.message).toBe('REGISTRY_REDIRECT_REFUSED');
        expect(hits[`/cross${REGISTRY_PATH}`]).toBe(1);
        expect(apiKeysSeen).toEqual(['fixture-api-key']);
        expect(otherHits).toBe(0);
    });

    test('a same-origin redirect loop stops after 5 redirects with the fixed code', async () => {
        await expect(loadRegistry({ baseUrl: `${originBase}/loop`, ...keys })).rejects.toThrow(/^REGISTRY_REDIRECT_REFUSED$/);
        expect(hits[`/loop${REGISTRY_PATH}`]).toBe(6);
        expect(otherHits).toBe(0);
    });

    test('the fetch uses a private axios instance on the http adapter with redirects off', async () => {
        const create = jest.spyOn(axios, 'create');
        const globalGet = jest.spyOn(axios, 'get');
        try {
            await expect(loadRegistry({ baseUrl: originBase, ...keys })).resolves.toHaveProperty('fixture');
            expect(create).toHaveBeenCalledWith(expect.objectContaining({ adapter: 'http', maxRedirects: 0 }));
            expect(globalGet).not.toHaveBeenCalled();
        } finally {
            create.mockRestore();
            globalGet.mockRestore();
        }
    });

    test('same-origin redirect is still followed', async () => {
        await expect(loadRegistry({ baseUrl: `${originBase}/same`, ...keys })).resolves.toHaveProperty('fixture');
        expect(hits[`/same${REGISTRY_PATH}`]).toBe(1);
        expect(hits[`/final${REGISTRY_PATH}`]).toBe(1);
        expect(otherHits).toBe(0);
    });
});
