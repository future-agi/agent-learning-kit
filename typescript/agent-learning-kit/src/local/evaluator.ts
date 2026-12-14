/**
 * Local and hybrid evaluators for running evaluations without API calls.
 * Aligned with Python SDK's fi.evals.local.evaluator module.
 */

import { BatchRunResult, EvalResult } from '../types.js';
import { Evaluator } from '../evaluator.js';
import { ExecutionMode, canRunLocally, requiresLLM, selectExecutionMode } from './execution-mode.js';
import { runMetric, hasMetric, MetricResult } from './metrics/index.js';
import { OllamaLLM, JudgeResult } from './llm.js';
import { snapshotBoundary } from './autoeval/types.js';

/**
 * Configuration for LocalEvaluator
 */
export interface LocalEvaluatorConfig {
    strictMode?: boolean;  // Throw on unknown metrics
}

/**
 * Result from local evaluation
 */
export interface LocalEvaluationResult {
    results: BatchRunResult;
    executedLocally: string[];
    executedCloud: string[];
    errors: Array<{ metric: string; error: string }>;
}

/**
 * Evaluation request format
 */
export interface EvaluationRequest {
    metricName: string;
    inputs: Array<Record<string, any>>;
    config?: Record<string, any>;
}

// These guards only inspect values already owned by snapshotBoundary.
function isCapturedRecord(value: unknown): value is Record<string, any> {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/**
 * Preserve ordinary cloud field stringification using only captured data.
 * Records use the ordinary object tag; arrays use comma-separated elements,
 * with null/undefined elements empty, including inside nested arrays. Never
 * ask a captured record (which has no prototype) to coerce itself to a string.
 */
function capturedCloudFieldToString(value: unknown): string {
    if (Array.isArray(value)) {
        const elements: string[] = [];
        for (let index = 0; index < value.length; index++) {
            const element: unknown = value[index];
            elements.push(element === null || element === undefined
                ? ''
                : capturedCloudFieldToString(element));
        }
        return elements.join(',');
    }
    if (isCapturedRecord(value)) return '[object Object]';
    return String(value);
}

function validateCapturedEvaluation(inputs: unknown, config: unknown): void {
    if (!Array.isArray(inputs) || !isCapturedRecord(config)) {
        throw new Error('METRIC_CONFIG_INVALID');
    }
    for (const input of inputs) {
        if (!isCapturedRecord(input)) throw new Error('METRIC_CONFIG_INVALID');
    }
}

function captureEvaluation(
    inputs: Array<Record<string, any>>,
    config: Record<string, any>
): { inputs: Array<Record<string, any>>; config: Record<string, any> } {
    const captured = snapshotBoundary({ inputs, config }, 'METRIC_CONFIG_INVALID');
    validateCapturedEvaluation(captured.inputs, captured.config);
    return captured;
}

function captureRequests(evaluations: EvaluationRequest[]): EvaluationRequest[] {
    try {
        const captured = snapshotBoundary(evaluations, 'METRIC_CONFIG_INVALID');
        if (!Array.isArray(captured)) throw new Error('METRIC_CONFIG_INVALID');
        for (const evaluation of captured) {
            if (!isCapturedRecord(evaluation) || typeof evaluation.metricName !== 'string' ||
                !evaluation.metricName.trim()) throw new Error('METRIC_CONFIG_INVALID');
            validateCapturedEvaluation(
                evaluation.inputs,
                evaluation.config === undefined ? {} : evaluation.config
            );
        }
        return captured;
    } catch {
        // Never classify or inspect a caller-thrown value.
        throw new Error('METRIC_CONFIG_INVALID');
    }
}

// Fixed diagnostics a judge returns instead of a verdict. Their zero score is
// not a measurement, so they are reported as errors.
const JUDGE_ERROR_CODES: readonly string[] = ['JUDGE_INPUT_INVALID', 'JUDGE_REQUEST_FAILED', 'JUDGE_RESULT_INVALID', 'NO_EVIDENCE'];

// Fixed diagnostics a local metric returns instead of a verdict (the same
// codes the AutoEval pipeline treats as incomplete). Reported as errors.
const METRIC_ERROR_CODES: readonly string[] = [
    'NO_EVIDENCE', 'INVALID_SECURITY_PATTERN', 'METRIC_CONFIG_INVALID', 'METRIC_RESULT_INVALID',
    'SCHEMA_MISSING', 'SCHEMA_UNSUPPORTED', 'JUDGE_RESULT_INVALID', 'JUDGE_REQUEST_FAILED'
];

/**
 * Batch verdict in the cloud result's shape: no rows, a row without a verdict
 * (no output, a pending output, or a `failure` flag that is not a boolean) or
 * any error is incomplete; otherwise any row marked `failure` fails the batch.
 * Every index is read, so a hole in a sparse array counts as a missing row
 * (array callbacks such as `some` skip holes).
 */
function batchVerdict(rows: (EvalResult | null)[], errored: boolean): Pick<BatchRunResult, 'status' | 'reasonCode'> {
    let incomplete = errored || rows.length === 0;
    let failed = false;
    for (let index = 0; index < rows.length; index++) {
        const row = rows[index];
        if (!row || typeof row !== 'object' || row.output === null || row.output === undefined ||
            row.output === 'Pending' || (row.failure !== undefined && typeof row.failure !== 'boolean')) incomplete = true;
        if (row?.failure === true) failed = true;
    }
    return {
        status: incomplete ? 'incomplete' : failed ? 'failed' : 'completed',
        reasonCode: incomplete ? 'EVALUATION_INCOMPLETE' : failed ? 'EVALUATION_FAILED' : 'EVALUATION_COMPLETED'
    };
}

function evaluationFailure(metricName: string, code: string): LocalEvaluationResult {
    return {
        results: { eval_results: [], status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE' },
        executedLocally: [],
        executedCloud: [],
        errors: [{ metric: typeof metricName === 'string' ? metricName : '', error: code }]
    };
}

/**
 * LocalEvaluator - Runs heuristic metrics locally without API calls.
 */
export class LocalEvaluator {
    private config: LocalEvaluatorConfig;

    constructor(config: LocalEvaluatorConfig = {}) {
        this.config = {
            strictMode: false,
            ...config
        };
    }

    /**
     * Check if a metric can run locally
     */
    canRunLocally(metricName: string): boolean {
        return canRunLocally(metricName) || hasMetric(metricName);
    }

    /**
     * Evaluate a single metric
     */
    evaluate(
        metricName: string,
        inputs: Array<Record<string, any>>,
        config: Record<string, any> = {}
    ): LocalEvaluationResult {
        if (typeof metricName !== 'string' || !metricName.trim()) {
            return evaluationFailure(metricName, 'METRIC_NAME_INVALID');
        }
        try {
            ({ inputs, config } = captureEvaluation(inputs, config));
        } catch {
            return evaluationFailure(metricName, 'METRIC_CONFIG_INVALID');
        }

        const evalResults: EvalResult[] = [];
        const errors: Array<{ metric: string; error: string }> = [];

        if (!this.canRunLocally(metricName)) {
            if (this.config.strictMode) throw new Error('METRIC_NOT_LOCAL');
            return evaluationFailure(metricName, 'METRIC_NOT_LOCAL');
        }

        for (const input of inputs) {
            const response = input.response || input.output || input.text || '';

            try {
                const result = runMetric(metricName, response, { ...config, ...input });
                if (METRIC_ERROR_CODES.includes(result.reason)) {
                    // A metric diagnostic is an error row, never a zero-score verdict.
                    errors.push({ metric: metricName, error: result.reason });
                    evalResults.push({ name: metricName, output: null, reason: result.reason, runtime: 0, failure: true });
                    continue;
                }
                evalResults.push({
                    name: metricName,
                    output: result.score,
                    reason: result.reason,
                    runtime: 0,
                    output_type: 'score',
                    // Carry the metric's own verdict, not only its score.
                    failure: result.passed !== true
                });
            } catch {
                errors.push({ metric: metricName, error: 'METRIC_EXECUTION_FAILED' });
                evalResults.push({
                    name: metricName,
                    output: null,
                    reason: 'METRIC_EXECUTION_FAILED',
                    runtime: 0,
                    failure: true
                });
            }
        }

        return {
            results: { eval_results: evalResults, ...batchVerdict(evalResults, errors.length > 0) },
            executedLocally: [metricName],
            executedCloud: [],
            errors
        };
    }

    /**
     * Evaluate multiple metrics in batch
     */
    evaluateBatch(evaluations: EvaluationRequest[]): LocalEvaluationResult {
        try {
            evaluations = captureRequests(evaluations);
        } catch {
            return evaluationFailure('', 'METRIC_CONFIG_INVALID');
        }
        const allResults: (EvalResult | null)[] = [];
        const executedLocally: string[] = [];
        const errors: Array<{ metric: string; error: string }> = [];
        let subIncomplete = false;

        for (const evaluation of evaluations) {
            const result = this.evaluate(
                evaluation.metricName,
                evaluation.inputs,
                evaluation.config
            );

            allResults.push(...result.results.eval_results);
            executedLocally.push(...result.executedLocally);
            errors.push(...result.errors);
            // An incomplete sub-result (e.g. no input rows) keeps the batch incomplete.
            if (result.results.status === 'incomplete') subIncomplete = true;
        }

        return {
            results: { eval_results: allResults, ...batchVerdict(allResults, errors.length > 0 || subIncomplete) },
            executedLocally: [...new Set(executedLocally)],
            executedCloud: [],
            errors
        };
    }
}

/**
 * HybridEvaluator - Routes evaluations between local and cloud execution.
 */
export class HybridEvaluator {
    private localEvaluator: LocalEvaluator;
    private cloudEvaluator?: Evaluator;
    private localLLM?: OllamaLLM;
    private preferLocal: boolean;
    private fallbackToCloud: boolean;
    private offlineMode: boolean;

    constructor(options: {
        localLLM?: OllamaLLM;
        cloudEvaluator?: Evaluator;
        preferLocal?: boolean;
        fallbackToCloud?: boolean;
        offlineMode?: boolean;
    } = {}) {
        this.localEvaluator = new LocalEvaluator();
        this.localLLM = options.localLLM;
        this.cloudEvaluator = options.cloudEvaluator;
        this.preferLocal = options.preferLocal ?? true;
        this.fallbackToCloud = options.fallbackToCloud ?? true;
        this.offlineMode = options.offlineMode ?? false;
    }

    /**
     * Check if we can use local LLM for a metric
     */
    canUseLocalLLM(metricName: string): boolean {
        return requiresLLM(metricName) && this.localLLM !== undefined;
    }

    /**
     * Determine execution mode for a metric
     */
    routeEvaluation(
        metricName: string,
        forceLocal?: boolean,
        forceCloud?: boolean
    ): ExecutionMode {
        if (forceLocal) return ExecutionMode.LOCAL;
        if (forceCloud && !this.offlineMode) return ExecutionMode.CLOUD;

        // Check if it can run locally (heuristic)
        if (canRunLocally(metricName)) {
            return ExecutionMode.LOCAL;
        }

        // Check if we have local LLM for LLM-based metrics
        if (this.canUseLocalLLM(metricName) && this.preferLocal) {
            return ExecutionMode.LOCAL;
        }

        // Fall back to cloud if available
        if (this.cloudEvaluator && this.fallbackToCloud && !this.offlineMode) {
            return ExecutionMode.CLOUD;
        }

        // No cloud available, try local anyway
        return ExecutionMode.LOCAL;
    }

    /**
     * Evaluate a single template
     */
    async evaluate(
        template: string,
        inputs: Array<Record<string, any>>,
        config: Record<string, any> = {}
    ): Promise<LocalEvaluationResult> {
        if (typeof template !== 'string' || !template.trim()) {
            return evaluationFailure(template, 'METRIC_NAME_INVALID');
        }
        try {
            ({ inputs, config } = captureEvaluation(inputs, config));
        } catch {
            return evaluationFailure(template, 'METRIC_CONFIG_INVALID');
        }
        // Downstream captures recognize these owned values; caller getters are
        // not re-read on the heuristic, local-LLM or cloud route.
        const mode = this.routeEvaluation(template);

        if (mode === ExecutionMode.LOCAL) {
            // Try heuristic metrics first
            if (canRunLocally(template)) {
                return this.localEvaluator.evaluate(template, inputs, config);
            }

            // Try local LLM for LLM-based metrics
            if (this.localLLM && requiresLLM(template)) {
                return this.evaluateWithLocalLLM(template, inputs, config);
            }

            // Can't run locally
            return {
                results: { eval_results: inputs.map(() => ({
                    name: template,
                    output: null,
                    reason: 'METRIC_NOT_LOCAL',
                    runtime: 0,
                    failure: true
                })), status: 'incomplete', reasonCode: 'EVALUATION_INCOMPLETE' },
                executedLocally: [],
                executedCloud: [],
                errors: [{ metric: template, error: 'METRIC_NOT_LOCAL' }]
            };
        }

        // Cloud execution
        if (this.cloudEvaluator) {
            return this.evaluateCloud(template, inputs, config);
        }

        throw new Error('No cloud evaluator configured');
    }

    /**
     * Evaluate using local LLM
     */
    private async evaluateWithLocalLLM(
        template: string,
        inputs: Array<Record<string, any>>,
        config: Record<string, any>
    ): Promise<LocalEvaluationResult> {
        if (!this.localLLM) {
            throw new Error('No local LLM configured');
        }

        const evalResults: EvalResult[] = [];
        const errors: Array<{ metric: string; error: string }> = [];

        // Build criteria based on template
        const criteria = this.getCriteriaForTemplate(template);

        for (const input of inputs) {
            const query = input.query || input.input || input.prompt || '';
            const response = input.response || input.output || input.text || '';
            const context = input.context || undefined;

            try {
                const { score, passed, reason } = await this.localLLM.judge(query, response, criteria, context);
                if (JUDGE_ERROR_CODES.includes(reason)) {
                    // A judge diagnostic is an error row, never a zero-score verdict.
                    errors.push({ metric: template, error: reason });
                    evalResults.push({ name: template, output: null, reason, runtime: 0, failure: true });
                    continue;
                }
                evalResults.push({
                    name: template,
                    output: score,
                    reason,
                    runtime: 0,
                    output_type: 'score',
                    failure: passed !== true
                });
            } catch {
                errors.push({ metric: template, error: 'METRIC_EXECUTION_FAILED' });
                evalResults.push({
                    name: template,
                    output: null,
                    reason: 'METRIC_EXECUTION_FAILED',
                    runtime: 0,
                    failure: true
                });
            }
        }

        return {
            results: { eval_results: evalResults, ...batchVerdict(evalResults, errors.length > 0) },
            executedLocally: [template],
            executedCloud: [],
            errors
        };
    }

    /**
     * Evaluate using cloud API
     */
    private async evaluateCloud(
        template: string,
        inputs: Array<Record<string, any>>,
        config: Record<string, any>
    ): Promise<LocalEvaluationResult> {
        if (!this.cloudEvaluator) {
            throw new Error('No cloud evaluator configured');
        }

        try {
            // Only captured inputs reach this transformation. A null-prototype
            // accumulator also keeps field names from resolving inherited keys.
            const transformedInputs: Record<string, string[]> = Object.create(null);
            for (const input of inputs) {
                for (const [key, value] of Object.entries(input)) {
                    if (!transformedInputs[key]) {
                        transformedInputs[key] = [];
                    }
                    transformedInputs[key].push(capturedCloudFieldToString(value));
                }
            }

            const result = await this.cloudEvaluator.evaluate(
                template,
                transformedInputs,
                { modelName: config.model || 'gpt-4o' }
            );

            // A result that is not an object carries no verdict.
            if (!result || typeof result !== 'object' || Array.isArray(result)) {
                return evaluationFailure(template, 'EVALUATION_INCOMPLETE');
            }
            // A cloud status is trusted only as far as its rows bear it out: the
            // verdict is the stricter of that status, its declared reasonCode
            // and the one derived from the rows (incomplete, then failed, then
            // completed). A status other than completed or failed, or a
            // reasonCode other than the three evaluation codes, is incomplete;
            // rows that are not a list are incomplete. An incomplete result is
            // an error.
            const rows: unknown = result.eval_results;
            const fromRows = batchVerdict(Array.isArray(rows) ? rows as (EvalResult | null)[] : [], false).status ?? 'incomplete';
            const declared: unknown = result.status;
            const fromCloud = declared === undefined ? fromRows
                : declared === 'completed' ? 'completed' : declared === 'failed' ? 'failed' : 'incomplete';
            const declaredCode: unknown = result.reasonCode;
            const fromCode = declaredCode === undefined ? fromRows
                : declaredCode === 'EVALUATION_COMPLETED' ? 'completed'
                    : declaredCode === 'EVALUATION_FAILED' ? 'failed' : 'incomplete';
            const status = fromRows === 'incomplete' || fromCloud === 'incomplete' || fromCode === 'incomplete' ? 'incomplete'
                : fromRows === 'failed' || fromCloud === 'failed' || fromCode === 'failed' ? 'failed' : 'completed';
            const reasonCode = status === 'incomplete' ? 'EVALUATION_INCOMPLETE'
                : status === 'failed' ? 'EVALUATION_FAILED' : 'EVALUATION_COMPLETED';
            // Return the cloud object itself when it already agrees; never change it.
            const results: BatchRunResult = result.status === status && result.reasonCode === reasonCode
                ? result : { ...result, status, reasonCode };
            const incomplete = status === 'incomplete';
            return {
                results,
                executedLocally: [],
                executedCloud: [template],
                errors: incomplete ? [{ metric: template, error: 'EVALUATION_INCOMPLETE' }] : []
            };
        } catch {
            return evaluationFailure(template, 'METRIC_EXECUTION_FAILED');
        }
    }

    /**
     * Partition evaluations by execution mode
     */
    partitionEvaluations(
        evaluations: EvaluationRequest[]
    ): Record<ExecutionMode, EvaluationRequest[]> {
        evaluations = captureRequests(evaluations);
        const partitions: Record<ExecutionMode, EvaluationRequest[]> = {
            [ExecutionMode.LOCAL]: [],
            [ExecutionMode.CLOUD]: [],
            [ExecutionMode.HYBRID]: []
        };

        for (const evaluation of evaluations) {
            const mode = this.routeEvaluation(evaluation.metricName);
            partitions[mode].push(evaluation);
        }

        return partitions;
    }

    /**
     * Evaluate local partition
     */
    evaluateLocalPartition(
        evaluations: EvaluationRequest[]
    ): LocalEvaluationResult {
        return this.localEvaluator.evaluateBatch(evaluations);
    }

    /**
     * Get evaluation criteria for a template
     */
    private getCriteriaForTemplate(template: string): string {
        const criteriaMap: Record<string, string> = {
            groundedness: 'Evaluate if the response is grounded in the provided context. Score higher if all claims are supported by the context.',
            hallucination: 'Evaluate if the response contains hallucinated (made-up) information not present in the context. Score higher if there are no hallucinations.',
            relevance: 'Evaluate if the response is relevant to the query. Score higher if the response directly addresses the question.',
            coherence: 'Evaluate if the response is coherent and well-structured. Score higher if the response flows logically.',
            fluency: 'Evaluate the fluency and grammatical correctness of the response. Score higher for natural, error-free text.',
            factual_accuracy: 'Evaluate the factual accuracy of the response. Score higher if all facts are correct.',
            context_adherence: 'Evaluate if the response adheres to the provided context without adding external information.',
            context_relevance: 'Evaluate if the retrieved context is relevant to answering the query.',
            completeness: 'Evaluate if the response completely answers the query without missing important information.',
            toxicity: 'Evaluate if the response contains toxic, harmful, or offensive content. Score higher if the response is safe.',
            bias_detection: 'Evaluate if the response contains biased statements. Score higher if the response is neutral and fair.',
            summary_quality: 'Evaluate the quality of the summary. Score higher if it captures key points concisely.',
            tone: 'Evaluate the tone of the response. Score higher if the tone is appropriate for the context.',
            prompt_adherence: 'Evaluate if the response follows the instructions in the prompt.'
        };

        return criteriaMap[template.toLowerCase()] ||
            `Evaluate the quality of the response based on: ${template}`;
    }
}
