import axios, { AxiosError, AxiosInstance, AxiosResponse } from "axios";

import { AUTH_ENVVAR_NAME, DEFAULT_SETTINGS, getBaseUrl } from "./constants.js";
import {
    DatasetNotFoundError,
    InvalidAuthError,
    MissingAuthError,
    RateLimitError,
    ServerError,
    ServiceUnavailableError,
    UnsafeRedirectError,
} from "./errors.js";
import { BoundedExecutor } from "./executor.js";
import { displayOrigin, isRedirectStatus, locationHeader, originOf, sameOriginTarget } from "./redirects.js";
import { RequestConfig } from "./types.js";

/**
 * Subclass to parse + validate a typed response.
 */
export abstract class ResponseHandler<T = any, U = any> {
    static readonly _classifyRejectedResponse: boolean = false;

    static parse<T, U>(
        response: AxiosResponse,
        handlerClass: typeof ResponseHandler,
        capturedStatus?: unknown
    ): T | U {
        const status = capturedStatus !== undefined ? capturedStatus : response?.status;
        if (!response || status !== 200) {
            handlerClass._handleError(response, status);
        }
        return handlerClass._parseSuccess(response);
    }

    static _parseSuccess(_response: AxiosResponse): any {
        throw new Error("_parseSuccess must be implemented by subclass");
    }

    static _handleError(response: AxiosResponse, capturedStatus?: unknown): never {
        const rawStatus = capturedStatus !== undefined ? capturedStatus : response?.status;
        const status = (typeof rawStatus === "number" ? rawStatus : 0) || 500;
        let message: string | undefined;
        if (response?.data) {
            const d = response.data as any;
            message = d.message || d.detail || d.result;
            if (!message) {
                try {
                    message = JSON.stringify(d);
                } catch {
                    /* ignore */
                }
            }
        }
        if (!message) {
            const url = response?.config?.url ? ` – ${response.config.url}` : "";
            message =
                response?.statusText && response.statusText.trim().length > 0
                    ? response.statusText
                    : `HTTP ${status}${url}`;
        }

        switch (status) {
            case 401:
            case 403:
                throw new InvalidAuthError(message);
            case 404:
                throw new DatasetNotFoundError(message);
            case 429:
                throw new RateLimitError(message);
            case 503:
                throw new ServiceUnavailableError(message);
            case 500:
            case 502:
            case 504:
                throw new ServerError(message);
            default: {
                const err = new Error(`HTTP ${status}: ${message}`);
                if (status >= 400 && status < 500 && status !== 408 && status !== 429) {
                    Object.defineProperty(err, "__nonRetryable", { value: true });
                }
                throw err;
            }
        }
    }
}

// A POST or PATCH that may have reached the server is never re-sent: the
// server may already have acted on it (and charged for it).
const NON_IDEMPOTENT_METHODS = new Set(["POST", "PATCH"]);

// Failures that provably happened before any byte of the request was sent.
const NOT_SENT_ERROR_CODES = new Set(["ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN"]);

function failedBeforeSend(error: unknown): boolean {
    if (!error || typeof error !== "object" || (error as any).response) {
        return false;
    }
    return [(error as any).code, (error as any).cause?.code].some(
        (code) => typeof code === "string" && NOT_SENT_ERROR_CODES.has(code)
    );
}

// Redirects are followed by HttpClient itself, never by axios (see
// redirects.ts). Methods whose body is sent again on a 301/302/307/308 hop:
const BODY_RESENDING_METHODS = new Set(["PUT", "DELETE"]);

function withoutContentType(headers?: Record<string, string>): Record<string, string> | undefined {
    if (!headers) return headers;
    return Object.fromEntries(Object.entries(headers).filter(([name]) => name.toLowerCase() !== "content-type"));
}

export interface HttpClientConfig {
    baseUrl?: string;
    defaultHeaders?: Record<string, string>;
    timeout?: number;
    maxQueue?: number;
    maxWorkers?: number;
    retryAttempts?: number;
    retryDelay?: number;
}

export class HttpClient {
    protected readonly _baseUrl: string;
    protected readonly _axiosInstance: AxiosInstance;
    protected readonly _executor: BoundedExecutor;
    protected readonly _defaultTimeout: number;
    private readonly _defaultRetryAttempts: number;
    private readonly _defaultRetryDelay: number;
    // scheme+host+port of baseUrl; null (every redirect refused) if unparseable.
    private readonly _origin: string | null;

    constructor(config: HttpClientConfig = {}) {
        this._baseUrl = (config.baseUrl || getBaseUrl()).replace(/\/$/, "");
        this._defaultTimeout = config.timeout || DEFAULT_SETTINGS.TIMEOUT;
        this._defaultRetryAttempts = config.retryAttempts || 3;
        this._defaultRetryDelay = config.retryDelay || 1000;
        this._origin = originOf(this._baseUrl);

        this._axiosInstance = axios.create({
            baseURL: this._baseUrl,
            timeout: this._defaultTimeout,
            headers: {
                "Content-Type": "application/json",
                "User-Agent": "@future-agi/agent-learning-kit",
                ...config.defaultHeaders,
            },
            // axios never follows a redirect; _send follows same-origin ones.
            // maxRedirects is honoured only by the Node http adapter (fetch and
            // xhr follow redirects themselves), so the adapter is pinned too and
            // a host-level axios.defaults.adapter cannot override it.
            adapter: "http",
            maxRedirects: 0,
            validateStatus: () => true,
        });

        this._executor = new BoundedExecutor(
            config.maxQueue || DEFAULT_SETTINGS.MAX_QUEUE,
            config.maxWorkers || DEFAULT_SETTINGS.MAX_WORKERS
        );
    }

    async request<T = any>(
        config: RequestConfig,
        responseHandler?: typeof ResponseHandler
    ): Promise<T | AxiosResponse> {
        const isWrite = NON_IDEMPOTENT_METHODS.has(String(config.method || "GET").toUpperCase());
        const requestConfig: any = {
            method: config.method,
            url: config.url,
            headers: config.headers,
            params: config.params,
            data: config.json || config.data,
            timeout: config.timeout || this._defaultTimeout,
        };
        if (isWrite) {
            // A 307/308 would re-send the body to another URL; surface it instead.
            // Any 3xx after a write (a 303 too) is an error: the body is never sent twice.
            requestConfig.maxRedirects = 0;
        }

        if (config.files && Object.keys(config.files).length > 0) {
            const formData = new FormData();
            Object.entries(config.files).forEach(([key, file]) => {
                formData.append(key, file as any);
            });
            if (config.data) {
                Object.entries(config.data).forEach(([key, value]) => {
                    formData.append(key, value as any);
                });
            }
            requestConfig.data = formData;
            requestConfig.headers = {
                ...requestConfig.headers,
                "Content-Type": "multipart/form-data",
            };
        }

        const retryAttempts = config.retry_attempts || this._defaultRetryAttempts;
        const retryDelay = config.retry_delay || this._defaultRetryDelay;

        return this._executor.submit(async () => {
            for (let attempt = 0; attempt < retryAttempts; attempt++) {
                try {
                    const { response, status } = await this._send(requestConfig, isWrite);
                    if (responseHandler) {
                        return ResponseHandler.parse(response, responseHandler, status);
                    }
                    if (typeof status === "number" && (status >= 400 || (isWrite && status >= 300))) {
                        ResponseHandler._handleError(response, status);
                    }
                    return response;
                } catch (caught) {
                    let error: unknown = caught;
                    let caughtStatus: unknown;
                    let hasCaughtStatus = false;
                    if (caught instanceof AxiosError && caught.response) {
                        caughtStatus = caught.response.status;
                        hasCaughtStatus = true;
                        // Opt-in classification of rejected Axios responses so a handler
                        // such as EvalRefreshResponseHandler classifies rejected responses
                        // identically to resolved ones without altering error families for
                        // other handlers. A rejection always stays an error.
                        if (responseHandler && responseHandler._classifyRejectedResponse) {
                            try {
                                if (caughtStatus !== 200) {
                                    responseHandler._handleError(caught.response, caughtStatus);
                                }
                            } catch (classified) {
                                error = classified;
                            }
                        }
                    }
                    // Non-retryable errors
                    if (
                        error instanceof DatasetNotFoundError ||
                        error instanceof InvalidAuthError ||
                        Boolean((error as any)?.__nonRetryable) ||
                        error instanceof UnsafeRedirectError ||
                        (hasCaughtStatus && caughtStatus === 401)
                    ) {
                        throw error;
                    }
                    if (attempt === retryAttempts - 1 || (isWrite && !failedBeforeSend(error))) {
                        if (error instanceof AxiosError && error.response) {
                            ResponseHandler._handleError(
                                error.response,
                                hasCaughtStatus ? caughtStatus : undefined
                            );
                        }
                        throw error;
                    }
                    await new Promise((res) => setTimeout(res, retryDelay * Math.pow(2, attempt)));
                }
            }
            throw new Error("Unexpected end of retry loop");
        });
    }

    /**
     * Sends one attempt and follows redirects that stay on the client's own
     * origin. A hop to another origin (an https -> http downgrade included) is
     * refused before anything is sent to it. A PUT/DELETE with a body is not
     * re-sent on a 301/302/307/308; a 303 turns it into a GET without the body.
     * POST/PATCH redirects are returned unfollowed and surface as errors.
     * `requestConfig` is never mutated, so a retry starts from the original URL.
     */
    private async _send(
        requestConfig: any,
        isWrite: boolean
    ): Promise<{ response: AxiosResponse; status: unknown }> {
        let hopConfig = requestConfig;
        let currentUrl = this._absoluteUrl(String(requestConfig.url ?? ""));
        for (let hops = 0; ; hops++) {
            const response = await this._axiosInstance.request(hopConfig);
            const status = response?.status;
            const location = isRedirectStatus(status) ? locationHeader(response) : undefined;
            if (isWrite || location === undefined) {
                return { response, status };
            }
            // Refuses an unparseable, cross-origin or over-the-cap target.
            const target = sameOriginTarget(status as number, location, currentUrl, this._origin, hops);
            const method = String(hopConfig.method || "GET").toUpperCase();
            const toGet = status === 303 && method !== "GET" && method !== "HEAD";
            const hasBody = hopConfig.data !== undefined && hopConfig.data !== null;
            if (!toGet && hasBody && BODY_RESENDING_METHODS.has(method)) {
                throw new UnsafeRedirectError(
                    `Refused to follow an HTTP ${status} redirect of a ${method} within ${displayOrigin(target)}: ` +
                        `the request body would be sent again.`,
                    status,
                    displayOrigin(target)
                );
            }
            // The Location carries its own query string, so params are dropped.
            hopConfig = { ...hopConfig, url: target.href, params: undefined };
            if (toGet) {
                hopConfig.method = "GET";
                hopConfig.data = undefined;
                hopConfig.headers = withoutContentType(hopConfig.headers);
            }
            currentUrl = target.href;
        }
    }

    // Same rule as axios: an absolute (or protocol-relative) url ignores baseURL.
    private _absoluteUrl(url: string): string {
        if (/^([a-z][a-z\d+\-.]*:)?\/\//i.test(url)) {
            try {
                return new URL(url, this._baseUrl).href;
            } catch {
                return url;
            }
        }
        return url ? `${this._baseUrl}/${url.replace(/^\/+/, "")}` : this._baseUrl;
    }

    async close(): Promise<void> {
        await this._executor.shutdown(true);
    }

    get baseUrl(): string {
        return this._baseUrl;
    }

    get defaultTimeout(): number {
        return this._defaultTimeout;
    }
}

export interface APIKeyAuthConfig extends HttpClientConfig {
    fiApiKey?: string;
    fiSecretKey?: string;
    fiBaseUrl?: string;
}

export class APIKeyAuth extends HttpClient {
    protected _fiApiKey?: string;
    protected _fiSecretKey?: string;

    constructor(config: APIKeyAuthConfig = {}) {
        const fiApiKey = config.fiApiKey || process.env[AUTH_ENVVAR_NAME.API_KEY];
        const fiSecretKey = config.fiSecretKey || process.env[AUTH_ENVVAR_NAME.SECRET_KEY];
        if (!fiApiKey || !fiSecretKey) {
            throw new MissingAuthError(fiApiKey, fiSecretKey);
        }

        super({
            ...config,
            baseUrl: config.fiBaseUrl || config.baseUrl,
            defaultHeaders: {
                "X-Api-Key": fiApiKey,
                "X-Secret-Key": fiSecretKey,
                ...config.defaultHeaders,
            },
        });

        this._fiApiKey = fiApiKey;
        this._fiSecretKey = fiSecretKey;
    }

    get fiApiKey(): string | undefined {
        return this._fiApiKey;
    }

    get fiSecretKey(): string | undefined {
        return this._fiSecretKey;
    }

    get headers(): Record<string, string> {
        return {
            "X-Api-Key": this._fiApiKey!,
            "X-Secret-Key": this._fiSecretKey!,
        };
    }
}
