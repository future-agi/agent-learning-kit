import {
    APIKeyAuth,
    ResponseHandler,
    HttpMethod,
    RequestConfig,
    Routes,
    InvalidAuthError,
    DatasetNotFoundError,
    RateLimitError,
    ServerError,
    ServiceUnavailableError,
    SDKException,
    InvalidValueType,
    MissingRequiredKey,
    AUTH_ENVVAR_NAME,
} from './core/index.js';
import { mapInputsToBackend } from './core/cloudRegistry.js';
import { snapshotBoundary } from './local/autoeval/types.js';
import { performance } from 'node:perf_hooks';
import { randomUUID } from 'node:crypto';

// With isAsync omitted, every evaluate() call (one row or many) is one async
// submission followed by per-row polling under a single overall deadline,
// configurable with pollTimeout (seconds) on the client or per call.
const DEFAULT_POLL_TIMEOUT_SECONDS = 600;
const ASYNC_POLL_INITIAL_DELAY_MS = 2_000;
const ASYNC_POLL_MAX_DELAY_MS = 10_000;
// A poll (sleep or GET) starts only while at least this much of the deadline remains.
const ASYNC_POLL_MIN_WINDOW_MS = 2_000;
const ASYNC_POLL_STATUSES = ['pending', 'PENDING', 'processing', 'PROCESSING', 'running', 'completed', 'COMPLETED', 'failed', 'FAILED'];

// The backend counts rows from the first input after mapping and coercion.
function inputRowCount(inputs: Record<string, unknown>): number {
    const [first] = Object.values(inputs);
    return Array.isArray(first) ? first.length : 1;
}

// A poll deadline is a finite number of seconds greater than zero.
function validPollTimeout(value: unknown): value is number {
    return typeof value === 'number' && Number.isFinite(value) && value > 0;
}


function coerceToApiInput(value: unknown): unknown {
    if (value === null || value === undefined) return value;
    if (typeof value === "string") return [value];
    if (Array.isArray(value)) {
        if (value.every(v => typeof v === "string")) return value;
        if (value.every(v => Array.isArray(v) && v.every(x => typeof x === "string"))) return value;
        return JSON.stringify(value);
    }
    if (typeof value === "object") return JSON.stringify(value);
    return value;
}
import { AxiosResponse } from 'axios';

import { Execution, normalizeStatus } from './execution.js';
import { EvalTemplate } from './templates.js';
import {
    BatchRunResult,
    EvalResult,
    EvalResultMetric,
    EvaluatorConfig,
    EvaluateOptions,
    PipelineEvalData,
    PipelineResult
} from './types.js';


function responseData(raw: any, code: string): any {
    try {
        const data = raw?.data;
        return snapshotBoundary(data === undefined ? raw : data, code);
    } catch { throw new Error(code); }
}

// Operate only on captured records. Envelopes have verdict state but need not
// carry output themselves; expanding their children must never erase that state.
function terminalState(row: any): 'completed' | 'failed' | 'incomplete' {
    if (!row || typeof row !== 'object' || Array.isArray(row) ||
        (row.eval_status !== undefined && row.eval_status !== 'completed' && row.eval_status !== 'failed') ||
        (row.failure !== undefined && typeof row.failure !== 'boolean') ||
        ('passed' in row && typeof row.passed !== 'boolean') ||
        ('status' in row && row.status !== 'completed' && row.status !== 'passed' && row.status !== 'failed') ||
        (row.error_message !== undefined && row.error_message !== null && typeof row.error_message !== 'string')) return 'incomplete';
    return row.failure === true || row.passed === false || row.status === 'failed' ||
        row.eval_status === 'failed' || !!row.error_message ? 'failed' : 'completed';
}

// The server's optional typed failure code: a non-empty string `error_code`
// on this one record. Nothing nested in it (result, denial) is ever read.
function failureCode(record: unknown): string | undefined {
    if (!record || typeof record !== 'object' || Array.isArray(record)) return undefined;
    const code = (record as any).error_code;
    return typeof code === 'string' && code ? code : undefined;
}

// A refusal with HTTP 403, 408 or 5xx never carries a code; any other
// refusal (in practice a 4xx) reads its top-level body only.
function refusalCarriesCode(status: unknown): boolean {
    return status !== 403 && status !== 408 && !(typeof status === 'number' && status >= 500);
}

// Absent code adds no key, so results without one keep their exact shape.
function withFailureCode(row: EvalResult, code: string | undefined): EvalResult {
    return code ? { ...row, error_code: code } : row;
}

// A refused blocking request; carries only a validated failure code.
class EvalRefusedError extends Error {
    constructor(message: string, readonly errorCode: string) { super(message); }
}

function refusal(message: string, code: string | undefined): Error {
    return code ? new EvalRefusedError(message, code) : new Error(message);
}

function validResultOutput(row: any): boolean {
    return row.output !== null && row.output !== undefined &&
        (typeof row.output !== 'number' || Number.isFinite(row.output)) &&
        (row.output_type === undefined || typeof row.output_type === 'string') &&
        (row.output_type !== 'score' || typeof row.output === 'number') &&
        (row.output_type !== 'boolean' || typeof row.output === 'boolean') &&
        (row.output_type !== 'text' || typeof row.output === 'string');
}

// Only documented payload channels retain backend content. Diagnostics are fixed.
function completedBatch(raw: any, warnings: NonNullable<BatchRunResult['warnings']> = []): BatchRunResult {
    try { raw = snapshotBoundary(raw, 'EVALUATION_RESULT_INVALID'); }
    catch { raw = undefined; }
    let incomplete = false;
    let failed = false;
    const invalid = (): EvalResult => ({ output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 });
    const status = raw?.status;
    if (status !== undefined && (typeof status !== 'string' ||
        (status !== 'completed' && status !== 'passed' && status !== 'failed'))) incomplete = true;
    if (status === 'failed') failed = true;
    const rows = Array.isArray(raw?.eval_results) ? Array.from(raw.eval_results) : [];
    if (rows.length === 0) incomplete = true;
    const eval_results = rows.map((value: any): EvalResult => {
        const state = terminalState(value);
        if (state === 'incomplete' || !validResultOutput(value) || value.output === 'Pending') {
            incomplete = true;
            return withFailureCode(invalid(), state === 'failed' ? failureCode(value) : undefined);
        }
        const row = value;
        const rowFailed = state === 'failed';
        failed = failed || rowFailed;
        return withFailureCode({
            name: row.name, output: row.output, data: row.data, error_localizer: row.error_localizer,
            reason: rowFailed ? 'EVALUATION_FAILED' : 'EVALUATION_COMPLETED', runtime: row.runtime ?? 0,
            output_type: row.output_type, eval_id: row.eval_id, model: row.model,
            error_localizer_enabled: row.error_localizer_enabled, failure: rowFailed,
            ...(typeof (row.error_code ?? row.refusal_code) === "string"
                ? { refusal_code: row.error_code ?? row.refusal_code }
                : {}),
            ...(typeof row.skipped_step === "string" ? { skipped_step: row.skipped_step } : {}),
            metadata: row.metadata && typeof row.metadata === 'object' && !Array.isArray(row.metadata)
                ? { usage: row.metadata.usage ?? {}, cost: row.metadata.cost ?? {}, explanation: {} } : undefined,
            metrics: row.metrics,
        }, rowFailed ? failureCode(row) : undefined);
    });
    return {
        eval_results: eval_results.length > 0 ? eval_results : [invalid()], warnings,
        status: incomplete ? 'incomplete' : failed ? 'failed' : 'completed',
        reasonCode: incomplete ? 'EVALUATION_INCOMPLETE' : failed ? 'EVALUATION_FAILED' : 'EVALUATION_COMPLETED',
    };
}

/**
 * Handles responses for evaluation requests
 */
export class EvalResponseHandler extends ResponseHandler<BatchRunResult, any> {
    public static _parseSuccess(response: AxiosResponse): BatchRunResult {
        // Revamped backend (post 2026-04-12) returns pure snake_case:
        //   { result: [{ evaluations: [{ name, reason, runtime, output,
        //     output_type, eval_id, model?, error_localizer_enabled?,
        //     error_localizer? }] }] }
        // Async / single-row paths sometimes return the eval wrapped in
        // { eval_status, result: <eval> } — handle both.
        let data: any;
        try { data = snapshotBoundary(response.data, 'EVALUATION_RESULT_INVALID') || {}; }
        catch { throw new Error('EVALUATION_RESULT_INVALID'); }
        // An HTTP 200 is not a refusal status, so its body code is never read.
        if (data.status === false) throw refusal('EVALUATION_BACKEND_REJECTED', undefined);
        if (data.status !== undefined && typeof data.status !== 'boolean') throw new Error('EVALUATION_RESULT_INVALID');
        const evalResults: (EvalResult | null)[] = [];

        const topResult = data.result;
        const outerList = Array.isArray(topResult)
            ? topResult
            : topResult && typeof topResult === "object"
                ? [topResult]
                : [];

        for (const item of outerList) {
            if (!item || typeof item !== 'object' || Array.isArray(item)) {
                evalResults.push({ output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 });
                continue;
            }
            const wrapped = item.eval_status !== undefined && 'result' in item ? item.result : item;
            if (!wrapped || typeof wrapped !== 'object' || Array.isArray(wrapped)) {
                evalResults.push({ output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 });
                continue;
            }
            const parentStates = [terminalState(item), terminalState(wrapped)];
            const parentIncomplete = parentStates.includes('incomplete');
            const parentFailed = parentStates.includes('failed');
            // A declared malformed/empty child group occupies an invalid slot;
            // do not fall back to an unrelated successful output on its parent.
            const evaluations = 'evaluations' in wrapped
                ? Array.isArray(wrapped.evaluations) && wrapped.evaluations.length > 0 ? wrapped.evaluations : [null]
                : [wrapped];

            for (const evaluation of evaluations) {
                const state = terminalState(evaluation);
                const output = evaluation && typeof evaluation === 'object'
                    ? 'output' in evaluation ? evaluation.output : evaluation.value : undefined;
                if (parentIncomplete || state === 'incomplete' ||
                    ('failure' in evaluation && typeof evaluation.failure !== 'boolean') ||
                    !validResultOutput({ output, output_type: evaluation.output_type })) {
                    // A well-formed failed row without a verdict (for example a
                    // denial) keeps the failure code on its own record.
                    const code = !parentIncomplete && state !== 'incomplete' && (parentFailed || state === 'failed')
                        ? failureCode(evaluation) : undefined;
                    evalResults.push(withFailureCode({ output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 }, code));
                    continue;
                }
                const failed = parentFailed || state === 'failed';

                // Legacy metadata passthrough (usage / cost / explanation)
                // — still returned by some v1 paths and consumed by
                // protect.ts.
                let legacyMetadata: Record<string, any> | undefined;
                if (evaluation.metadata) {
                    let metadata: any = evaluation.metadata;
                    if (typeof metadata === "string") {
                        try { metadata = JSON.parse(metadata); } catch { /* ignore */ }
                    }
                    if (metadata && typeof metadata === "object") {
                        legacyMetadata = {
                            usage: metadata.usage ?? {},
                            cost: metadata.cost ?? {},
                            explanation: {},
                        };
                    }
                }

                evalResults.push(withFailureCode({
                    name: evaluation.name ?? "",
                    output,
                    reason: output === 'Pending' ? 'EVALUATION_INCOMPLETE' : failed ? 'EVALUATION_FAILED' : 'EVALUATION_COMPLETED',
                    runtime: evaluation.runtime ?? 0,
                    output_type: evaluation.output_type,
                    eval_id: evaluation.eval_id,
                    model: evaluation.model,
                    error_localizer_enabled: evaluation.error_localizer_enabled,
                    error_localizer: evaluation.error_localizer ?? null,
                    // Legacy v1 fields (optional, used by Protect)
                    data: evaluation.data,
                    failure: failed ? true : evaluation.failure,
                    metadata: legacyMetadata,
                    metrics: Array.isArray(evaluation.metrics)
                        ? evaluation.metrics.map((m: any): EvalResultMetric => ({
                              id: m.id,
                              value: m.value,
                          }))
                        : undefined,
                    // Only the row's own record carries its code, never its parent group.
                }, failed ? failureCode(evaluation) : undefined));
            }
        }

        return { eval_results: evalResults,
            ...(evalResults.length === 0 || evalResults.some(row => row?.output === 'Pending' || row?.output === null || row?.output === undefined)
                ? { status: 'incomplete' as const, reasonCode: 'EVALUATION_INCOMPLETE' as const } : {}) } as BatchRunResult;
    }

    public static _handleError(response: AxiosResponse): never {
        if (response.status === 403) throw new InvalidAuthError();
        // Only a validated failure code is read from a refusal body, at its top
        // level; never its text.
        let code: string | undefined;
        try {
            if (refusalCarriesCode(response.status)) code = failureCode(snapshotBoundary(response?.data, 'EVALUATION_RESULT_INVALID'));
        } catch { code = undefined; }
        throw refusal(response.status === 400 ? 'EVALUATION_BAD_REQUEST' : 'EVALUATION_REQUEST_FAILED', code);
    }
}

// The async submission: an HTTP error is a refusal read exactly as for a
// blocking request; any other reply is returned raw, so the acknowledgement
// keeps its eval_ids. As without a handler, only a status of 400 or more is an
// error; ResponseHandler.parse also calls this for 201-399, which pass through.
class EvalSubmitResponseHandler extends ResponseHandler<any, any> {
    public static _parseSuccess(response: AxiosResponse): any {
        return response;
    }

    public static _handleError(response: AxiosResponse): never {
        if (!response || response.status >= 400) EvalResponseHandler._handleError(response);
        return undefined as never;
    }
}

/**
 * Handles responses for evaluation info requests
 */
export class EvalInfoResponseHandler extends ResponseHandler<Record<string, any>, any> {
    public static _parseSuccess(response: AxiosResponse): Record<string, any> {
        const data = responseData(response, 'EVALUATION_INFO_INVALID');
        if (data?.result && typeof data.result === 'object') {
            return data.result;
        } else {
            throw new Error('EVALUATION_INFO_INVALID');
        }
    }

    public static _handleError(response: AxiosResponse): never {
        if (response.status === 400) {
            // In TypeScript with axios, it's more common to let the caller handle response.data
            throw new Error('EVALUATION_INFO_BAD_REQUEST');
        }
        if (response.status === 403) {
            throw new InvalidAuthError();
        }
        throw new Error('EVALUATION_INFO_REQUEST_FAILED');
    }
}

class FinalPollRequestError extends Error {}

// Only unknown-id and auth responses are terminal. In particular, a newly
// submitted id can give a 404 until the replica sees it.
class EvalPollResponseHandler extends ResponseHandler<any, any> {
    public static _parseSuccess(response: AxiosResponse): any {
        const body = responseData(response, 'EVALUATION_RESULT_INVALID');
        // Axios can return undecoded text instead of throwing on truncated JSON.
        // There is no status to classify until a response can be read.
        if (typeof body === 'string') throw new Error('EVALUATION_REQUEST_FAILED');
        return body;
    }

    public static _handleError(response: AxiosResponse, capturedStatus?: unknown): never {
        if ([400, 401, 403].includes((capturedStatus !== undefined ? capturedStatus : response?.status) as number)) {
            throw new FinalPollRequestError();
        }
        throw new Error('EVALUATION_REQUEST_FAILED');
    }
}

// The message of the backend's JSON error (HTTP 400) for an unknown eval_id.
// The error envelope carries no code specific to this case, so the message is matched.
const EVALUATION_NOT_FOUND = 'Evaluation not found.';

// True only when the body is the backend's JSON error for an unknown eval_id.
function isMissingEvaluation(response: AxiosResponse | undefined): boolean {
    try {
        const data: unknown = response?.data;
        if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
        const body = data as Record<string, unknown>;
        if (body.status !== false) return false;
        return ['result', 'message', 'detail', 'error'].some(key => {
            const value = body[key];
            return typeof value === 'string' && value.trim() === EVALUATION_NOT_FOUND;
        });
    } catch { return false; }
}

// A normalized media type (for example 'text/html'), or null for any other value.
function mediaType(raw: unknown): string | null {
    if (typeof raw !== 'string') return null;
    const media = raw.split(';')[0].trim().toLowerCase();
    return /^[a-z0-9!#$&^_.+-]+\/[a-z0-9!#$&^_.+-]+$/.test(media) ? media : null;
}

// The media type of a response (for example 'text/html'), or null when it is missing or malformed.
function responseContentType(response: AxiosResponse | undefined): string | null {
    try {
        const headers: any = response?.headers;
        return mediaType(typeof headers?.get === 'function' ? headers.get('content-type') : headers?.['content-type']);
    } catch { return null; }
}

// An integer HTTP status (100-599), or null for any other value.
function httpStatus(value: unknown): number | null {
    return typeof value === 'number' && Number.isInteger(value) && value >= 100 && value <= 599 ? value : null;
}

/**
 * An error raised when an evaluation result read fails with an HTTP status.
 * Carries the validated HTTP status and normalized media type without echoing
 * the response body.
 */
export interface EvaluationHttpError extends Error {
    readonly status: number | null;
    readonly contentType: string | null;
}

// Errors of an existing family (auth, rate limit, server, unavailable) raised
// for an eval result read. Each carries the HTTP status and media type.
const refreshHttpErrors = new WeakSet<object>();

function withHttpMetadata<E extends Error>(error: E, status: unknown, contentType: unknown): E {
    Object.assign(error, { status: httpStatus(status), contentType: mediaType(contentType) });
    refreshHttpErrors.add(error);
    return error;
}

// An HTTP error answer to an eval result read, raised once the transport's
// retries are spent. It carries the status and media type, never the body.
class EvaluationTransportError extends SDKException implements EvaluationHttpError {
    constructor(public readonly status: number | null, public readonly contentType: string | null) {
        super('EVALUATION_REQUEST_FAILED');
    }

    getErrorCode(): string {
        return 'EVALUATION_REQUEST_FAILED';
    }
}

// The backend's JSON error (HTTP 400) for an unknown eval_id. It is a
// not-found error, so the transport never sends the read again.
class EvaluationNotFoundError extends DatasetNotFoundError implements EvaluationHttpError {
    public readonly status = 400;

    constructor(public readonly contentType: string | null) {
        super('EVALUATION_REQUEST_FAILED');
    }

    getErrorCode(): string {
        return 'EVALUATION_NOT_FOUND';
    }
}

/**
 * Narrow an unknown thrown value to an {@link EvaluationHttpError} carrying
 * validated `status` and `contentType` metadata from an evaluation result read.
 */
export function isEvaluationHttpError(error: unknown): error is EvaluationHttpError {
    return (
        error instanceof EvaluationTransportError ||
        error instanceof EvaluationNotFoundError ||
        (error instanceof Error && refreshHttpErrors.has(error))
    );
}

// Reads an Execution handle's eval result. Any 2xx is read as a result. Only
// auth errors (401/403) and the backend's JSON error for an unknown eval_id
// (400) are final; the transport retries any other HTTP error under its
// backoff. The last one keeps its existing family (RateLimitError for 429,
// ServiceUnavailableError for 503, ServerError for 500/502/504) or else ends
// as an EvaluationTransportError, always with its status and media type.
class EvalRefreshResponseHandler extends ResponseHandler<any, any> {
    public static readonly _classifyRejectedResponse = true;

    public static _parseSuccess(response: AxiosResponse): any {
        return response;
    }

    public static _handleError(response: AxiosResponse, capturedStatus?: unknown): never {
        // Use the status captured once by ResponseHandler.parse / HttpClient.request.
        const status = httpStatus(capturedStatus !== undefined ? capturedStatus : response?.status);
        // Returning lets ResponseHandler.parse read a 2xx (such as 202) like a 200.
        if (status !== null && status >= 200 && status < 300) return undefined as never;
        const contentType = responseContentType(response);
        if (status === 401 || status === 403) throw withHttpMetadata(new InvalidAuthError(), status, contentType);
        if (status === 400 && isMissingEvaluation(response)) throw new EvaluationNotFoundError(contentType);
        if (status === 429) throw withHttpMetadata(new RateLimitError('EVALUATION_REQUEST_FAILED'), status, contentType);
        if (status === 503) throw withHttpMetadata(new ServiceUnavailableError('EVALUATION_REQUEST_FAILED'), status, contentType);
        if (status === 500 || status === 502 || status === 504) {
            throw withHttpMetadata(new ServerError('EVALUATION_REQUEST_FAILED'), status, contentType);
        }
        throw new EvaluationTransportError(status, contentType);
    }
}

/**
 * Client for evaluating LLM test cases
 * Aligned with Python SDK API
 */
export class Evaluator extends APIKeyAuth {
    private readonly maxWorkers: number;
    // Default overall poll deadline (seconds) for evaluate() with isAsync omitted.
    private readonly pollTimeout: number;
    private evalInfoCache = new Map<string, Record<string, any>>();
    // Monotonic clock (ms) and sleep for async batch polling; replaceable in tests.
    private _pollNow: () => number = () => performance.now();
    private _pollSleep: (ms: number) => Promise<void> = ms => new Promise(resolve => setTimeout(resolve, ms));

    // Catch only the transport await: validation/mapping errors outside this
    // boundary retain their contracts. Never attach the original error/cause.
    private async requestWithFixedDiagnostics(config: RequestConfig, handler?: typeof ResponseHandler): Promise<any> {
        try { return await (handler === undefined ? this.request(config) : this.request(config, handler)); }
        catch (error) {
            let ErrorType: new (message?: string) => Error = Error;
            // An eval result read's HTTP error keeps only its status and media
            // type, each read once and kept only when valid.
            let httpError: Error | undefined;
            let metadata: { status: unknown; contentType: unknown } | undefined;
            try {
                if (error instanceof EvaluationNotFoundError) httpError = new EvaluationNotFoundError(mediaType(error.contentType));
                else if (error instanceof EvaluationTransportError) httpError = new EvaluationTransportError(httpStatus(error.status), mediaType(error.contentType));
                else if (error instanceof InvalidAuthError) ErrorType = InvalidAuthError;
                else if (error instanceof DatasetNotFoundError) ErrorType = DatasetNotFoundError;
                else if (error instanceof RateLimitError) ErrorType = RateLimitError;
                else if (error instanceof ServerError) ErrorType = ServerError;
                else if (error instanceof ServiceUnavailableError) ErrorType = ServiceUnavailableError;
                else if (error instanceof SDKException) ErrorType = SDKException;
                if (!httpError && error instanceof Error && refreshHttpErrors.has(error)) {
                    const source = error as Error & { status?: unknown; contentType?: unknown };
                    metadata = { status: source.status, contentType: source.contentType };
                }
            } catch { /* An unexpected rejected value is not a diagnostic channel. */ }
            if (httpError) throw httpError;
            const rebuilt = new ErrorType('EVALUATION_REQUEST_FAILED');
            throw metadata ? withHttpMetadata(rebuilt, metadata.status, metadata.contentType) : rebuilt;
        }
    }

    // Platform credentials (Langfuse)
    private readonly langfuseSecretKey?: string;
    private readonly langfusePublicKey?: string;
    private readonly langfuseHost?: string;

    constructor(options: EvaluatorConfig = {}) {
        options = snapshotBoundary(options, 'EVALUATION_CONFIG_INVALID');
        if (!options || typeof options !== 'object' || Array.isArray(options)) throw new Error('EVALUATION_CONFIG_INVALID');
        for (const key of ['fiApiKey', 'fiSecretKey', 'fiBaseUrl', 'langfuseSecretKey', 'langfusePublicKey', 'langfuseHost'] as const) {
            if (options[key] !== undefined && typeof options[key] !== 'string') throw new Error('EVALUATION_CONFIG_INVALID');
        }
        for (const key of ['timeout', 'maxQueue', 'maxWorkers'] as const) {
            const value = options[key];
            if (value !== undefined && (typeof value !== 'number' || !Number.isFinite(value) || value < 0 ||
                (key !== 'timeout' && !Number.isSafeInteger(value)) || (key === 'maxWorkers' && value === 0))) throw new Error('EVALUATION_CONFIG_INVALID');
        }
        if (options.pollTimeout !== undefined && !validPollTimeout(options.pollTimeout)) throw new Error('EVALUATION_CONFIG_INVALID');
        const fiApiKey = process.env.FI_API_KEY || options.fiApiKey;
        const fiSecretKey = process.env.FI_SECRET_KEY || options.fiSecretKey;
        const fiBaseUrl = process.env.FI_BASE_URL || options.fiBaseUrl;

        super({ ...options, fiApiKey, fiSecretKey, fiBaseUrl });
        this.maxWorkers = options.maxWorkers || 8;
        this.pollTimeout = options.pollTimeout ?? DEFAULT_POLL_TIMEOUT_SECONDS;

        // Platform credentials
        this.langfuseSecretKey = options.langfuseSecretKey || process.env.LANGFUSE_SECRET_KEY;
        this.langfusePublicKey = options.langfusePublicKey || process.env.LANGFUSE_PUBLIC_KEY;
        this.langfuseHost = options.langfuseHost || process.env.LANGFUSE_HOST;
    }

    public async evaluate(
        evalTemplates: string | EvalTemplate | (string | EvalTemplate)[],
        inputs: Record<string, string | string[]>,
        options: EvaluateOptions = {}
    ): Promise<BatchRunResult> {
        ({ evalTemplates, inputs, options } = snapshotBoundary({ evalTemplates, inputs, options }, 'EVALUATION_CONFIG_INVALID'));
        if (!inputs || typeof inputs !== 'object' || Array.isArray(inputs)) throw new Error('REQUIRED_INPUT_MISSING');
        if (!options || typeof options !== 'object' || Array.isArray(options)) throw new Error('EVALUATION_CONFIG_INVALID');
        if (options.timeout !== undefined && (typeof options.timeout !== 'number' || !Number.isFinite(options.timeout) || options.timeout < 0)) throw new Error('EVALUATION_CONFIG_INVALID');
        if (options.pollTimeout !== undefined && !validPollTimeout(options.pollTimeout)) throw new Error('EVALUATION_CONFIG_INVALID');
        for (const key of ['traceEval', 'isAsync', 'errorLocalizer'] as const) if (options[key] !== undefined && typeof options[key] !== 'boolean') throw new Error('EVALUATION_CONFIG_INVALID');
        for (const key of ['modelName', 'customEvalName', 'platform'] as const) if (options[key] !== undefined && typeof options[key] !== 'string') throw new Error('EVALUATION_CONFIG_INVALID');
        const {
            timeout,
            modelName,
            customEvalName,
            traceEval: initialTraceEval = false,
            platform,
            isAsync,
            errorLocalizer = false,
            evalConfig,
            pollTimeout = this.pollTimeout ?? DEFAULT_POLL_TIMEOUT_SECONDS,
        } = options;

        if (typeof evalTemplates !== 'string' && evalTemplates !== null && typeof evalTemplates === 'object' &&
            typeof (evalTemplates as any)[Symbol.iterator] === 'function') {
            evalTemplates = Array.from(evalTemplates as (string | EvalTemplate)[]);
            if (evalTemplates.length === 0) throw new Error('EVALUATION_TEMPLATES_EMPTY');
            if (evalTemplates.length > 1) {
                const batches = await Promise.all(evalTemplates.map(template => this.evaluate(template, inputs, options)));
                const incomplete = batches.some(batch => batch.status === 'incomplete');
                const failed = batches.some(batch => batch.status === 'failed');
                return {
                    eval_results: batches.flatMap(batch => batch.eval_results),
                    warnings: batches.flatMap(batch => batch.warnings ?? []),
                    status: incomplete ? 'incomplete' : failed ? 'failed' : 'completed',
                    reasonCode: incomplete ? 'EVALUATION_INCOMPLETE' : failed ? 'EVALUATION_FAILED' : 'EVALUATION_COMPLETED',
                };
            }
        }

        // Handle platform configuration (e.g., Langfuse)
        if (platform) {
            if (typeof evalTemplates === 'string' && typeof inputs === 'object' && customEvalName) {
                return this._configureEvaluations(
                    evalTemplates,
                    inputs,
                    platform,
                    customEvalName,
                    modelName
                );
            } else {
                throw new Error("Invalid arguments for platform configuration");
            }
        }

        let traceEval = initialTraceEval;
        let spanId: string | undefined = undefined;
        const warnings: NonNullable<BatchRunResult['warnings']> = [];
        const disableTracing = () => {
            traceEval = false;
            spanId = undefined;
            if (!warnings.includes('TRACING_UNAVAILABLE')) warnings.push('TRACING_UNAVAILABLE');
        };

        const extractName = (t: string | EvalTemplate): string | undefined => {
            if (typeof t === 'string') {
                return t;
            }
            if (t !== null && typeof t === 'object' && typeof t.eval_name === 'string') {
                return t.eval_name;
            }
            return undefined;
        };

        const firstTemplate = Array.isArray(evalTemplates) ? evalTemplates[0] : evalTemplates;
        const evalName = extractName(firstTemplate);

        if (!evalName) {
            throw new TypeError("Unsupported eval_templates argument. Expect eval template class/obj or name str.");
        }

        // Optional telemetry can fail independently; it must not skip evaluation.
        if (traceEval) {
            try {
                if (!customEvalName) throw new Error('TRACING_UNAVAILABLE');
                const otel = await import('@opentelemetry/api');
                const { checkCustomEvalConfigExists } = await import('@traceai/fi-core');
                const currentSpan = otel.trace.getSpan(otel.context.active());
                if (!currentSpan?.isRecording()) throw new Error('TRACING_UNAVAILABLE');
                const spanContext = currentSpan.spanContext();
                if (!otel.isSpanContextValid(spanContext)) throw new Error('TRACING_UNAVAILABLE');
                const provider = otel.trace.getTracerProvider() as any;
                const resource = provider.resource || (currentSpan as any).resource;
                const projectName = resource?.attributes?.project_name ?? resource?.attributes?.['service.name'];
                if (!projectName) throw new Error('TRACING_UNAVAILABLE');
                const exists = await checkCustomEvalConfigExists(projectName, [{
                    custom_eval_name: customEvalName, eval_name: evalName, mapping: {}, config: {},
                }]);
                if (exists !== false) throw new Error('TRACING_UNAVAILABLE');
                spanId = spanContext.spanId;
            } catch {
                disableTracing();
                console.warn('TRACING_UNAVAILABLE');
            }
        }

        if (Array.isArray(inputs)) {
            throw new TypeError("'inputs' must be a dictionary, array-of-dicts is not supported.");
        }

        // Validation errors reject before transport; never submit unmapped input.
        const mappedInputs = await mapInputsToBackend(evalName, inputs, {
            baseUrl: this.baseUrl, apiKey: this.fiApiKey, secretKey: this.fiSecretKey,
        });

        // The api accepts strings, list[str], or list[list[str]]. Serialize
        // dict / list-of-dicts / list-of-mixed values (e.g. conversation
        // messages) to JSON so users can pass native objects without
        // manually stringifying.
        const transformedApiInputs: Record<string, any> = {};
        for (const [key, value] of Object.entries(mappedInputs)) {
            transformedApiInputs[key] = coerceToApiInput(value);
        }

        const finalApiPayload: Record<string, any> = {
            eval_name: evalName,
            inputs: transformedApiInputs,
            model: modelName,
            span_id: spanId,
            custom_eval_name: customEvalName,
            trace_eval: traceEval,
            is_async: isAsync ?? false,
            error_localizer: errorLocalizer,
        };

        if (evalConfig) {
            finalApiPayload.config = { params: evalConfig };
        }

        const timeoutMs = timeout !== undefined ? timeout * 1000 : this.defaultTimeout * 1000;

        // One fresh key per call (each template of a multi-template call is its
        // own call), whatever isAsync is. Sent on the submitting POST only,
        // never on the GET polls.
        const headers = { 'Idempotency-Key': randomUUID() };

        // Omitted isAsync: submit asynchronously and poll, for any row count.
        if (isAsync === undefined) {
            return this._evaluateAsyncBatch(evalName, { ...finalApiPayload, is_async: true }, timeoutMs, warnings, headers, pollTimeout);
        }

        try {
            // Exactly one submission: the transport must not resend this POST.
            const response = await this.request(
                {
                    method: HttpMethod.POST,
                    url: `${this.baseUrl}/${Routes.evaluatev2}`,
                    json: finalApiPayload,
                    timeout: timeoutMs,
                    retry_attempts: 1,
                    headers,
                },
                EvalResponseHandler
            ) as BatchRunResult;
            return completedBatch(response, warnings);
        } catch (error) {
            let code: string | undefined;
            try {
                if (error instanceof EvalRefusedError) code = failureCode({ error_code: error.errorCode });
            } catch { /* An unexpected rejected value is not a diagnostic channel. */ }
            return {
                eval_results: [withFailureCode({ name: evalName, output: null, failure: true, reason: 'EVALUATION_REQUEST_FAILED', runtime: 0 }, code)],
                status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE', warnings,
            };
        }
    }

    // One async submission (a single row or a batch), then a status poll per
    // returned row id under one overall deadline of pollTimeout seconds.
    // Never raises and never resubmits: every outcome maps onto a result row.
    private async _evaluateAsyncBatch(
        evalName: string,
        payload: Record<string, any>,
        timeoutMs: number,
        warnings: NonNullable<BatchRunResult['warnings']>,
        headers: Record<string, string>,
        pollTimeout: number,
    ): Promise<BatchRunResult> {
        const notSubmitted = (reason: string, code?: string): BatchRunResult => ({
            eval_results: [withFailureCode({ name: evalName, output: null, failure: true, reason, runtime: 0 }, code)],
            status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE', warnings,
        });
        let body: any;
        try {
            // Exactly one submission: the transport must not resend this POST.
            const raw = await this.request({
                method: HttpMethod.POST,
                url: `${this.baseUrl}/${Routes.evaluatev2}`,
                json: payload,
                timeout: timeoutMs,
                retry_attempts: 1,
                headers,
            }, EvalSubmitResponseHandler);
            body = responseData(raw, 'EVALUATION_RESULT_INVALID');
        } catch (error) {
            // A refused submission keeps its code, as a refused blocking request does.
            let code: string | undefined;
            try {
                code = error instanceof EvalRefusedError ? failureCode({ error_code: error.errorCode }) : undefined;
            } catch { /* An unexpected rejected value is not a diagnostic channel. */ }
            return notSubmitted('EVALUATION_REQUEST_FAILED', code);
        }
        if (!body || typeof body !== 'object' || (body.status !== undefined && body.status !== true)) {
            // A reply below 400 is not a refusal status, so its body code is never read.
            return notSubmitted('EVALUATION_REQUEST_FAILED', undefined);
        }
        const groups = body.result;
        const evaluations = Array.isArray(groups) && groups.length === 1 && groups[0] && typeof groups[0] === 'object'
            ? groups[0].evaluations : undefined;
        const inputRows = inputRowCount(payload.inputs);
        // An empty batch polls whatever the backend acknowledged (one slot per
        // acknowledged entry, in order) rather than dropping it. With nothing
        // acknowledged either, report an explicit failure, never an empty success.
        const rowCount = inputRows > 0 ? inputRows : Array.isArray(evaluations) ? evaluations.length : 0;
        if (rowCount === 0) return notSubmitted('EVALUATION_RESULT_INVALID');

        // The submitted batch determines the slots, not the number of ids returned.
        type RowState = 'pending' | 'completed' | 'failed' | 'incomplete';
        const ids: (string | undefined)[] = [];
        const names: string[] = [];
        const rows: (EvalResult | null)[] = [];
        const states: RowState[] = [];
        for (let i = 0; i < rowCount; i++) {
            const evaluation = Array.isArray(evaluations) ? evaluations[i] : undefined;
            const usable = evaluation && typeof evaluation === 'object' && !Array.isArray(evaluation);
            const id = usable && typeof evaluation.eval_id === 'string' && evaluation.eval_id.trim() ? evaluation.eval_id as string : undefined;
            const name = usable && typeof evaluation.name === 'string' ? evaluation.name as string : evalName;
            ids.push(id);
            names.push(name);
            // A row refused at submission has no id; it keeps any failure code.
            rows.push(id === undefined ? withFailureCode({ name, output: null, failure: true, reason: 'EVALUATION_RESULT_INVALID', runtime: 0 },
                usable ? failureCode(evaluation) : undefined) : null);
            states.push(id === undefined ? 'incomplete' : 'pending');
        }

        // One monotonic deadline for the whole call; every sleep and every
        // GET is bounded by the time left, and none starts once less than
        // the minimum poll window remains.
        const deadline = this._pollNow() + pollTimeout * 1000;
        const timeLeft = () => deadline - this._pollNow();
        let delay = ASYNC_POLL_INITIAL_DELAY_MS;
        while (states.includes('pending')) {
            const remaining = timeLeft();
            if (remaining < ASYNC_POLL_MIN_WINDOW_MS) break;
            await this._pollSleep(Math.min(delay, remaining));
            delay = Math.min(delay * 2, ASYNC_POLL_MAX_DELAY_MS);
            for (let i = 0; i < ids.length; i++) {
                if (states[i] !== 'pending') continue;
                const left = timeLeft();
                if (left < ASYNC_POLL_MIN_WINDOW_MS) break;
                const bound = Number.isFinite(timeoutMs) && timeoutMs > 0 ? Math.min(left, timeoutMs) : left;
                const outcome = await this._pollAsyncRow(ids[i]!, names[i], Math.max(1, Math.floor(bound)));
                if (outcome) {
                    rows[i] = outcome.row;
                    states[i] = outcome.state;
                }
            }
        }
        for (let i = 0; i < ids.length; i++) {
            if (states[i] !== 'pending') continue;
            // Not finished by the deadline: keep the id so the caller can fetch it
            // later. The POST is never sent again.
            rows[i] = {
                name: names[i], output: null, failure: true, runtime: 0, eval_id: ids[i],
                reason: `EVALUATION_INCOMPLETE: timed out after ${pollTimeout} seconds; ` +
                    `fetch eval_id ${ids[i]} later with Evaluator.getExecution()`,
            };
            states[i] = 'incomplete';
        }

        const incomplete = states.includes('incomplete');
        const failed = states.includes('failed');
        return {
            eval_results: rows, warnings,
            status: incomplete ? 'incomplete' : failed ? 'failed' : 'completed',
            reasonCode: incomplete ? 'EVALUATION_INCOMPLETE' : failed ? 'EVALUATION_FAILED' : 'EVALUATION_COMPLETED',
        };
    }

    // Returns undefined while the row is still pending or after a retryable
    // poll error; otherwise the row's terminal result.
    private async _pollAsyncRow(
        evalId: string,
        name: string,
        timeoutMs: number,
    ): Promise<{ row: EvalResult; state: 'completed' | 'failed' | 'incomplete' } | undefined> {
        const terminal = (reason: string) => ({
            row: { name, output: null, failure: true, reason, runtime: 0, eval_id: evalId } as EvalResult,
            state: 'incomplete' as const,
        });
        let raw: any;
        try {
            raw = await this.request({
                method: HttpMethod.GET,
                url: `${this.baseUrl}/${Routes.get_eval_result}`,
                params: { eval_id: evalId },
                timeout: timeoutMs,
                retry_attempts: 1,
            }, EvalPollResponseHandler);
        } catch (error) {
            let permanent = false;
            try {
                permanent = error instanceof FinalPollRequestError || error instanceof InvalidAuthError;
            } catch { /* An unexpected rejected value is not a diagnostic channel. */ }
            return permanent ? terminal('EVALUATION_REQUEST_FAILED') : undefined;
        }
        let body: any;
        try { body = responseData(raw, 'EVALUATION_RESULT_INVALID'); }
        catch { return terminal('EVALUATION_RESULT_INVALID'); }
        // Envelope: { status, result: { eval_status, result: <row> } }
        const payload = body && typeof body === 'object' ? body.result : undefined;
        if (!body || typeof body !== 'object' || (body.status !== undefined && body.status !== true) ||
            !payload || typeof payload !== 'object' || Array.isArray(payload)) return terminal('EVALUATION_RESULT_INVALID');
        const token = payload.eval_status;
        if (typeof token !== 'string' || !ASYNC_POLL_STATUSES.includes(token)) return terminal('EVALUATION_RESULT_INVALID');
        const status = normalizeStatus(token);
        if (status === 'pending' || status === 'processing') return undefined;

        const parentState = terminalState({ ...payload, eval_status: status });
        if (parentState === 'incomplete' && status !== 'failed') return terminal('EVALUATION_RESULT_INVALID');
        const failedVerdict = status === 'failed' || parentState === 'failed';
        const inner = payload.result;
        const hasRecord = inner !== null && typeof inner === 'object' && !Array.isArray(inner);
        const withFailureDetails = (row: EvalResult): EvalResult => {
            const source = hasRecord ? inner : payload;
            const message = [source.error_message, source.reason, inner].find(v => typeof v === 'string' && v);
            // Keep failure text available to the caller without copying it to
            // the fixed reason code or into logs when the row is serialized.
            if (message) Object.defineProperty(row, 'error_message', { value: message });
            // The typed code is read from the row's own record only, never from
            // the poll result object around it or a denial.
            const code = hasRecord ? failureCode(inner) : undefined;
            if (code) row.error_code = code;
            const denial = source.denial;
            if (denial && typeof denial === 'object' && !Array.isArray(denial)) {
                row.status_code = typeof denial.code === 'string' && denial.code.toLowerCase() === 'rate_limited' ? 429 : 402;
            }
            return row;
        };
        if (hasRecord && parentState !== 'incomplete') {
            // Map the record with the blocking parser itself (EvalResponseHandler,
            // then completedBatch, as evaluate() does for a blocking response),
            // so every field and default matches a blocking call for that record.
            let batch: BatchRunResult | undefined;
            try {
                batch = completedBatch(EvalResponseHandler._parseSuccess({ data: { status: true, result: [{ evaluations: [
                    failedVerdict ? { ...inner, eval_status: 'failed' } : inner,
                ] }] } } as unknown as AxiosResponse));
            } catch { batch = undefined; }
            const parsed = batch?.eval_results[0];
            if (batch && parsed && (batch.status === 'completed' || batch.status === 'failed')) {
                // The polled id fills a missing eval_id: the caller needs it.
                const row: EvalResult = { ...parsed, eval_id: parsed.eval_id || evalId };
                // An execution failure has no verdict, even if its record contains a value.
                if (status === 'failed') row.output = null;
                return { row: failedVerdict ? withFailureDetails(row) : row, state: batch.status };
            }
        }
        // A failed row without a usable output (for example a credit or rate
        // denial) is reported as failed; it carries no verdict.
        if (!failedVerdict) return terminal('EVALUATION_RESULT_INVALID');
        const failure = terminal('EVALUATION_FAILED');
        withFailureDetails(failure.row);
        return failure;
    }

    private async _get_eval_info(evalName: string): Promise<Record<string, any>> {
        if (this.evalInfoCache.has(evalName)) {
            return this.evalInfoCache.get(evalName)!;
        }

        const response = await this.requestWithFixedDiagnostics(
            {
                method: HttpMethod.GET,
                url: `${this.baseUrl}/${Routes.get_eval_templates}`,
            },
            EvalInfoResponseHandler
        ) as Record<string, any>[];

        const evalInfo = response.find(item => item.name === evalName);

        if (!evalInfo) {
            throw new Error('TEMPLATE_UNKNOWN');
        }

        this.evalInfoCache.set(evalName, evalInfo);
        return evalInfo;
    }

    public async list_evaluations(): Promise<Record<string, any>[]> {
        const config: RequestConfig = {
            method: HttpMethod.GET,
            url: `${this.baseUrl}/${Routes.get_eval_templates}`
        };
        const response = await this.requestWithFixedDiagnostics(config, EvalInfoResponseHandler) as Record<string, any>[];
        return response;
    }

    /**
     * Get the raw evaluation status payload by ID (unparsed).
     * For a higher-level handle that understands the status envelope and
     * can be awaited, use `getExecution` instead.
     */
    public async getEvalResult(evalId: string): Promise<Record<string, any>> {
        if (typeof evalId !== 'string' || !evalId.trim()) throw new Error('EVALUATION_INPUT_INVALID');
        const config: RequestConfig = {
            method: HttpMethod.GET,
            url: `${this.baseUrl}/${Routes.get_eval_result}`,
            params: { eval_id: evalId },
            timeout: this.defaultTimeout * 1000,
        };
        const response = await this.requestWithFixedDiagnostics(config);
        return responseData(response, 'EVALUATION_RESULT_INVALID');
    }

    /**
     * Evaluate a pipeline
     */
    public async evaluatePipeline(
        projectName: string,
        version: string,
        evalData: PipelineEvalData[]
    ): Promise<Record<string, any>> {
        evalData = snapshotBoundary(evalData, 'EVALUATION_INPUT_INVALID');
        if (typeof projectName !== 'string' || !projectName.trim() || typeof version !== 'string' ||
            !Array.isArray(evalData) || evalData.length === 0) throw new Error('EVALUATION_INPUT_INVALID');
        const apiPayload = {
            project_name: projectName,
            version: version,
            eval_data: evalData
        };

        const config: RequestConfig = {
            method: HttpMethod.POST,
            url: `${this.baseUrl}/${Routes.evaluate_pipeline}`,
            json: apiPayload,
            timeout: this.defaultTimeout * 1000,
        };

        const response = await this.requestWithFixedDiagnostics(config);
        return responseData(response, 'EVALUATION_RESULT_INVALID');
    }

    /**
     * Get pipeline evaluation results
     */
    public async getPipelineResults(
        projectName: string,
        versions: string[]
    ): Promise<Record<string, any>> {
        versions = snapshotBoundary(versions, 'EVALUATION_INPUT_INVALID');
        if (typeof projectName !== 'string' || !Array.isArray(versions) || !versions.every(v => typeof v === 'string')) {
            throw new TypeError("versions must be an array of strings");
        }

        const config: RequestConfig = {
            method: HttpMethod.GET,
            url: `${this.baseUrl}/${Routes.evaluate_pipeline}`,
            params: {
                project_name: projectName,
                versions: versions.join(',')
            },
            timeout: this.defaultTimeout * 1000,
        };

        const response = await this.requestWithFixedDiagnostics(config);
        return responseData(response, 'EVALUATION_RESULT_INVALID');
    }

    /**
     * Configure evaluations on a specified platform (e.g., Langfuse)
     * @private
     */
    private async _configureEvaluations(
        evalTemplates: string,
        inputs: Record<string, any>,
        platform: string,
        customEvalName: string,
        modelName?: string
    ): Promise<BatchRunResult> {
        const kwargs: Record<string, any> = {};

        if (platform === "langfuse") {
            kwargs.langfuse_secret_key = this.langfuseSecretKey;
            kwargs.langfuse_public_key = this.langfusePublicKey;
            kwargs.langfuse_host = this.langfuseHost;
        }

        try {
            const otel = await import('@opentelemetry/api');
            const currentSpan = otel.trace.getSpan(otel.context.active());

            if (currentSpan && currentSpan.isRecording()) {
                const spanContext = currentSpan.spanContext();
                if (otel.isSpanContextValid(spanContext)) {
                    kwargs.span_id = spanContext.spanId;
                    kwargs.trace_id = spanContext.traceId;
                }
            }
        } catch {
            throw new Error('PLATFORM_CONTEXT_UNAVAILABLE');
        }

        if (!kwargs.span_id || !kwargs.trace_id) throw new Error('PLATFORM_CONTEXT_UNAVAILABLE');

        const apiPayload = {
            eval_config: {
                eval_templates: evalTemplates,
                inputs: inputs,
                model_name: modelName
            },
            custom_eval_name: customEvalName,
            platform: platform,
            ...kwargs
        };

        const config: RequestConfig = {
            method: HttpMethod.POST,
            url: `${this.baseUrl}/${Routes.configure_evaluations}`,
            json: apiPayload,
            timeout: this.defaultTimeout * 1000,
        };

        let response;
        try {
            response = await this.request(config);
        } catch {
            throw new Error('PLATFORM_REQUEST_FAILED');
        }
        const batch = responseData(response, 'PLATFORM_RESULT_INVALID');
        const result = completedBatch(batch);
        if (result.status === 'incomplete') throw new Error('PLATFORM_RESULT_INVALID');
        return result;
    }

    // ------------------------------------------------------------------
    // Async submission / execution handles
    // ------------------------------------------------------------------

    /**
     * Submit an eval for async execution. Returns an `Execution` handle
     * immediately; call `handle.wait()` or `Evaluator.getExecution(id)`
     * to poll until completion.
     *
     * Internally forces `is_async=true` so the backend records the
     * evaluation and starts a worker without holding the HTTP connection.
     */
    public async submit(
        evalTemplates: string | EvalTemplate | (string | EvalTemplate)[],
        inputs: Record<string, string | string[]>,
        options: {
            timeout?: number;
            modelName?: string;
            customEvalName?: string;
            traceEval?: boolean;
            errorLocalizer?: boolean;
        } = {}
    ): Promise<Execution> {
        ({ evalTemplates, inputs, options } = snapshotBoundary({ evalTemplates, inputs, options }, 'EVALUATION_CONFIG_INVALID'));
        if (!inputs || typeof inputs !== 'object' || Array.isArray(inputs) || !options || typeof options !== 'object') throw new Error('EVALUATION_CONFIG_INVALID');
        if (Array.isArray(evalTemplates) && evalTemplates.length !== 1) throw new Error('ASYNC_TEMPLATE_COUNT_INVALID');
        if (options.timeout !== undefined && (typeof options.timeout !== 'number' || !Number.isFinite(options.timeout) || options.timeout < 0)) throw new Error('EVALUATION_CONFIG_INVALID');
        for (const key of ['traceEval', 'errorLocalizer'] as const) if (options[key] !== undefined && typeof options[key] !== 'boolean') throw new Error('EVALUATION_CONFIG_INVALID');
        const extractName = (t: string | EvalTemplate): string | undefined => {
            if (typeof t === 'string') return t;
            if (typeof t === 'object' && t.eval_name) return t.eval_name;
            return undefined;
        };

        const firstTemplate = Array.isArray(evalTemplates)
            ? evalTemplates[0]
            : evalTemplates;
        const evalName = extractName(firstTemplate);
        if (!evalName) {
            throw new TypeError(
                "Unsupported evalTemplates argument. Expect template class/obj or name string."
            );
        }

        const transformedInputs: Record<string, string[]> = {};
        for (const [key, value] of Object.entries(inputs)) {
            transformedInputs[key] = Array.isArray(value) ? value : [value];
        }

        const payload = {
            eval_name: evalName,
            inputs: transformedInputs,
            model: options.modelName,
            span_id: undefined,
            custom_eval_name: options.customEvalName,
            trace_eval: options.traceEval ?? false,
            is_async: true,
            error_localizer: options.errorLocalizer ?? false,
        };

        const timeoutMs =
            options.timeout !== undefined
                ? options.timeout * 1000
                : (this.defaultTimeout ?? 30) * 1000;

        const raw = (await this.requestWithFixedDiagnostics({
            method: HttpMethod.POST,
            url: `${this.baseUrl}/${Routes.evaluatev2}`,
            json: payload,
            timeout: timeoutMs,
        })) as any;
        const body = responseData(raw, 'EVALUATION_RESULT_INVALID');

        if (!body || (body.status !== undefined && body.status !== true)) {
            throw new Error(
                'ASYNC_SUBMIT_REJECTED'
            );
        }
        const results = body?.result;
        if (!Array.isArray(results) || results.length !== 1) {
            throw new Error(
                'ASYNC_SUBMIT_RESULT_INVALID'
            );
        }
        const evaluations = results[0]?.evaluations ?? [];
        if (!Array.isArray(evaluations) || evaluations.length !== 1) throw new Error('ASYNC_SUBMIT_RESULT_INVALID');
        const firstEval = evaluations[0] ?? {};
        const executionId: string | undefined = firstEval.eval_id;
        if (typeof executionId !== 'string' || !executionId.trim()) {
            throw new Error(
                'ASYNC_SUBMIT_ID_MISSING'
            );
        }

        const handle = new Execution({
            id: String(executionId),
            kind: 'eval',
            status: 'pending',
        });
        handle._setRefresher(() => this._refreshEvalExecution(String(executionId)));
        return handle;
    }

    /**
     * Fetch the latest state of an async single-eval execution by id.
     * Returns an `Execution` with a refresher attached — call
     * `handle.wait()` to block until completion.
     */
    public async getExecution(executionId: string): Promise<Execution> {
        if (typeof executionId !== 'string' || !executionId.trim()) throw new Error('EVALUATION_INPUT_INVALID');
        const handle = await this._refreshEvalExecution(executionId);
        handle._setRefresher(() => this._refreshEvalExecution(executionId));
        return handle;
    }

    private async _refreshEvalExecution(executionId: string): Promise<Execution> {
        // A 400 is final only for the backend's JSON error for an unknown eval_id;
        // any other HTTP error is retried under the transport's backoff.
        const raw = (await this.requestWithFixedDiagnostics({
            method: HttpMethod.GET,
            url: `${this.baseUrl}/${Routes.get_eval_result}`,
            params: { eval_id: executionId },
            timeout: (this.defaultTimeout ?? 30) * 1000,
        }, EvalRefreshResponseHandler)) as any;
        const body = responseData(raw, 'EVALUATION_RESULT_INVALID');
        // Envelope: { status, result: { eval_status, result: <dict|str>, error_message? } }
        const payload = body?.result ?? {};
        const token = payload.eval_status;
        const validStatus = typeof token === 'string' && ['pending', 'PENDING', 'processing', 'PROCESSING', 'running', 'completed', 'COMPLETED', 'failed', 'FAILED'].some(value => token === value);
        let status = validStatus ? normalizeStatus(token) : 'failed' as const;
        const rawResult = payload.result;
        let parsedResult: EvalResult | null = null;
        let errorLocalizer: Record<string, any> | null = null;
        let errorMessage: string | null = null;
        if (!validStatus || (!body || (body.status !== undefined && body.status !== true)) || payload.error_message) {
            status = 'failed'; errorMessage = 'EVALUATION_RESULT_INVALID';
        }
        if (status === 'completed') {
            // The async status aliases have already been checked and normalized.
            // Other verdict fields on the enclosing payload still constrain its child.
            const parentState = terminalState({ ...payload, eval_status: status });
            const row = rawResult && typeof rawResult === 'object' && !Array.isArray(rawResult)
                ? { ...rawResult, output: 'output' in rawResult ? rawResult.output : rawResult.value } : null;
            const batch = completedBatch({ eval_results: [row] });
            if (parentState !== 'completed' || batch.status !== 'completed') {
                status = 'failed'; errorMessage = 'EVALUATION_RESULT_INVALID';
            } else {
                parsedResult = batch.eval_results[0];
                errorLocalizer = parsedResult?.error_localizer ?? null;
            }
        }
        if (status === 'failed' && !errorMessage) errorMessage = 'EVALUATION_FAILED';

        return new Execution({
            id: executionId,
            kind: 'eval',
            status,
            result: parsedResult,
            errorMessage,
            errorLocalizer,
        });
    }
}

/**
 * Convenience function to run a single or batch of evaluations.
 * @param evalTemplates - Evaluation name string (e.g., "Factual Accuracy") or list of templates.
 * @param inputs - Single test case or list of test cases as dictionaries.
 * @param options - Optional parameters for the evaluation.
 * @returns BatchRunResult containing evaluation results.
 */
export const evaluate = (
    evalTemplates: string | EvalTemplate | (string | EvalTemplate)[],
    inputs: Record<string, string | string[]>,
    options: EvaluatorConfig & EvaluateOptions = {}
): Promise<BatchRunResult> => {
    ({ evalTemplates, inputs, options } = snapshotBoundary({ evalTemplates, inputs, options }, 'EVALUATION_CONFIG_INVALID'));
    const { fiApiKey, fiSecretKey, fiBaseUrl, ...evalOptions } = options;
    return new Evaluator({ fiApiKey, fiSecretKey, fiBaseUrl }).evaluate(evalTemplates, inputs, evalOptions);
};

/**
 * Convenience function to fetch information about all available evaluation templates.
 * @returns A list of evaluation template information dictionaries.
 */
export const list_evaluations = (options: EvaluatorConfig = {}): Promise<Record<string, any>[]> => {
    options = snapshotBoundary(options, 'EVALUATION_CONFIG_INVALID');
    const { fiApiKey, fiSecretKey, fiBaseUrl } = options;
    return new Evaluator({ fiApiKey, fiSecretKey, fiBaseUrl }).list_evaluations();
};

/**
 * Convenience function to get an evaluation result by ID.
 * @param evalId - The evaluation ID.
 * @param options - Optional Evaluator configuration.
 * @returns The evaluation result.
 */
export const get_eval_result = (
    evalId: string,
    options: EvaluatorConfig = {}
): Promise<Record<string, any>> => {
    options = snapshotBoundary(options, 'EVALUATION_CONFIG_INVALID');
    const { fiApiKey, fiSecretKey, fiBaseUrl } = options;
    return new Evaluator({ fiApiKey, fiSecretKey, fiBaseUrl }).getEvalResult(evalId);
};

/**
 * Convenience function to evaluate a pipeline.
 * @param projectName - The project name.
 * @param version - The version string.
 * @param evalData - The evaluation data.
 * @param options - Optional Evaluator configuration.
 * @returns The evaluation response.
 */
export const evaluate_pipeline = (
    projectName: string,
    version: string,
    evalData: PipelineEvalData[],
    options: EvaluatorConfig = {}
): Promise<Record<string, any>> => {
    options = snapshotBoundary(options, 'EVALUATION_CONFIG_INVALID');
    const { fiApiKey, fiSecretKey, fiBaseUrl } = options;
    return new Evaluator({ fiApiKey, fiSecretKey, fiBaseUrl }).evaluatePipeline(projectName, version, evalData);
};

/**
 * Convenience function to get pipeline evaluation results.
 * @param projectName - The project name.
 * @param versions - List of versions.
 * @param options - Optional Evaluator configuration.
 * @returns The pipeline results.
 */
export const get_pipeline_results = (
    projectName: string,
    versions: string[],
    options: EvaluatorConfig = {}
): Promise<Record<string, any>> => {
    options = snapshotBoundary(options, 'EVALUATION_CONFIG_INVALID');
    const { fiApiKey, fiSecretKey, fiBaseUrl } = options;
    return new Evaluator({ fiApiKey, fiSecretKey, fiBaseUrl }).getPipelineResults(projectName, versions);
};
