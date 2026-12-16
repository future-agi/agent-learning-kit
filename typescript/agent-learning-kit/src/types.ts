/**
 * @fileoverview Type definitions for the AI Evaluation SDK.
 * These types are aligned with the Python SDK for API compatibility.
 * @module types
 */

/**
 * Configuration parameter definition for evaluation templates.
 */
interface ConfigParam {
  /** The parameter type (e.g., 'string', 'number', 'boolean') */
  type: string;
  /** Default value for the parameter */
  default?: any;
}

/**
 * Possible configuration values for evaluation templates.
 * These correspond to various metric-specific settings that can be customized.
 */
interface ConfigPossibleValues {
  /** Minimum length constraint for text validation */
  min_length?: number;
  /** List of validation rules to apply */
  validations?: string[];
  /** Custom prompt for LLM-based evaluation */
  eval_prompt?: string;
  /** Substring to search for in text */
  substring?: string;
  /** Model identifier for LLM evaluations */
  model?: string;
  /** Code snippet for code-based evaluations */
  code?: string;
  /** List of keywords to check for */
  keywords?: string[];
  /** Single keyword to check for */
  keyword?: string;
  /** Threshold below which evaluation fails */
  failure_threshold?: number;
  /** HTTP headers for webhook/API evaluations */
  headers?: Record<string, string>;
  /** Whether string comparisons are case-sensitive */
  case_sensitive?: boolean;
  /** Similarity comparison method to use */
  comparator?: string;
  /** Payload data for webhook evaluations */
  payload?: Record<string, any>;
  /** URL for webhook or API evaluations */
  url?: string;
  /** Input text for evaluation */
  input?: string;
  /** Maximum length constraint for text validation */
  max_length?: number;
  /** Whether multiple choices are allowed */
  multi_choice?: boolean;
  /** System prompt for LLM evaluations */
  system_prompt?: string;
  /** Regex pattern for pattern matching */
  pattern?: string;
  /** Criteria description for grading evaluations */
  grading_criteria?: string;
  /** JSON schema for structure validation */
  _schema?: string;
  /** Custom rule prompt for rule-based evaluation */
  rule_prompt?: string;
  /** List of valid choices for selection evaluations */
  choices?: string[];
}

/**
 * Represents an annotation for a specific field in a datapoint.
 * Used for logging and tracking field-level metadata in evaluations.
 */
interface DatapointFieldAnnotation {
  /** Name of the field being annotated */
  field_name: string;
  /** Text content of the annotation */
  text: string;
  /** Type/category of annotation (e.g., 'label', 'correction', 'comment') */
  annotation_type: string;
  /** Additional notes or context for the annotation */
  annotation_note: string;
}

/**
 * Represents a single metric within an evaluation result.
 * Used for detailed breakdown of evaluation scores.
 *
 * @example
 * ```typescript
 * const metric: EvalResultMetric = {
 *   id: 'accuracy',
 *   value: 0.92
 * };
 * ```
 */
interface EvalResultMetric {
  /** Unique identifier or name for this metric */
  id: string | number;
  /** Metric value (can be numeric score, string label, or array of values) */
  value: string | number | any[];
}

/**
 * Represents the result of a single LLM evaluation.
 * Aligned with Python SDK structure for API compatibility.
 *
 * @example
 * ```typescript
 * const result: EvalResult = {
 *   name: 'Factual Accuracy',
 *   output: 0.95,
 *   reason: 'EVALUATION_COMPLETED',
 *   runtime: 1.23,
 *   output_type: 'score'
 * };
 * ```
 */
interface EvalResult {
  /** Name of the evaluation metric (optional for backwards compat with v1 responses) */
  name?: string;
  /** Evaluation output (typically a score 0-1, boolean, or structured data) */
  output?: any;
  /**
   * Short, fixed reason for this row's outcome.
   *
   * Cloud results (`evaluate()`, `Evaluator.evaluate()` and `Execution.result`)
   * carry one of these codes, never the backend's explanation text:
   * - `'EVALUATION_COMPLETED'`: the row completed and was not marked failed.
   * - `'EVALUATION_FAILED'`: the backend marked the row failed.
   * - `'EVALUATION_RESULT_INVALID'`: the row was missing, malformed or not finished.
   * - `'EVALUATION_REQUEST_FAILED'`: the evaluation request did not complete.
   *
   * `'EVALUATION_INCOMPLETE'` marks a row still pending, from parsing a
   * response with `EvalResponseHandler` directly. When an omitted-`isAsync`
   * row is not finished by the poll deadline, `evaluate()` gives it a reason
   * that starts with `'EVALUATION_INCOMPLETE: timed out after <N> seconds'`,
   * where `<N>` is the `pollTimeout` used (default 600), and names its
   * `eval_id` (also kept in the `eval_id` field). Local
   * evaluator results carry the local metric's own reason string.
   */
  reason?: string;
  /** Backend failure message on a failed async poll. Read explicitly; not included in JSON diagnostics. */
  readonly error_message?: string;
  /**
   * Typed failure code sent by the server for a failed or refused row, for
   * callers to branch on the failure type. Set only when the server sends a
   * non-empty string `error_code`; `undefined` (and absent from the object)
   * otherwise, including for every row from a server that does not send one.
   */
  error_code?: string;
  /** Equivalent blocking-request status for a polled usage denial. */
  status_code?: 402 | 429;
  /** Execution time in seconds */
  runtime: number;
  /** Type of output ('score', 'boolean', 'json', 'text') */
  output_type?: string;
  /** Unique identifier for async evaluations */
  eval_id?: string;
  /** Model used by the eval (populated by the revamped v2 backend) */
  model?: string;
  /** Whether error localization was enabled for this run */
  error_localizer_enabled?: boolean;
  /** Error localization analysis dict (present when enabled and available) */
  error_localizer?: Record<string, any> | null;
  /** Post-evaluation step that could not complete after grading, when reported */
  skipped_step?: string | null;
  /** Machine-readable code when an item was refused without being graded */
  refusal_code?: string | null;
  /** @deprecated Legacy field returned by the v1 `/sdk/api/v1/eval/` path. */
  data?: Record<string, any> | any[];
  /** @deprecated Legacy field returned by the v1 `/sdk/api/v1/eval/` path. */
  failure?: boolean;
  /**
   * Usage and cost metadata when the backend sends it. On cloud results
   * `explanation` is always an empty object; explanation text is not surfaced.
   */
  metadata?: string | any[] | Record<string, any>;
  /** Detailed metrics breakdown */
  metrics?: EvalResultMetric[];
}

/**
 * Represents the result of a batch evaluation run.
 * Contains an array of individual evaluation results.
 *
 * @example
 * ```typescript
 * const batchResult: BatchRunResult = {
 *   eval_results: [
 *     { name: 'Accuracy', output: 0.95, runtime: 1.2 },
 *     { name: 'Relevance', output: 0.88, runtime: 0.9 }
 *   ]
 * };
 * ```
 */
interface BatchRunResult {
  /** Array of evaluation results (null entries indicate failed evaluations) */
  eval_results: (EvalResult | null)[];
  /** Completion is distinct from a quality verdict; absent evidence is incomplete. */
  status?: 'completed' | 'failed' | 'incomplete';
  /** Fixed, value-free aggregate diagnostic, including on ERROR/incomplete batches. */
  reasonCode?: 'EVALUATION_COMPLETED' | 'EVALUATION_FAILED' | 'EVALUATION_INCOMPLETE';
  /** Optional telemetry may fail without skipping actual evaluation. */
  warnings?: ('TRACING_UNAVAILABLE')[];
  coverage?: { required: number; executed: number; completed: number; skipped: number; errored: number };
}

/**
 * Standard input field names required by various evaluation templates.
 * Use these to ensure correct field naming when providing evaluation inputs.
 */
enum RequiredKeys {
  /** Raw text content */
  text = "text",
  /** LLM response/output to evaluate */
  response = "response",
  /** User query/question */
  query = "query",
  /** Context information for grounding */
  context = "context",
  /** Expected/reference response for comparison */
  expected_response = "expected_response",
  /** Expected/reference text for comparison */
  expected_text = "expected_text",
  /** Document content for analysis */
  document = "document",
  /** Generic input field */
  input = "input",
  /** Generic output field */
  output = "output",
  /** Prompt template or content */
  prompt = "prompt",
  /** URL of image for vision evaluations */
  image_url = "image_url",
  /** Input image URL for image comparisons */
  input_image_url = "input_image_url",
  /** Output image URL for image comparisons */
  output_image_url = "output_image_url",
  /** Actual JSON for structure comparison */
  actual_json = "actual_json",
  /** Expected JSON for structure comparison */
  expected_json = "expected_json",
  /** Conversation messages array */
  messages = "messages"
}

/**
 * Tags for categorizing evaluation templates.
 * Used for filtering and organizing available evaluations.
 */
enum EvalTags {
  /** Conversational/dialogue evaluations */
  CONVERSATION = "CONVERSATION",
  /** Hallucination detection evaluations */
  HALLUCINATION = "HALLUCINATION",
  /** Retrieval-Augmented Generation evaluations */
  RAG = "RAG",
  /** Beta/upcoming evaluation features */
  FUTURE_EVALS = "FUTURE_EVALS",
  /** LLM-as-judge evaluations */
  LLMS = "LLMS",
  /** Custom user-defined evaluations */
  CUSTOM = "CUSTOM",
  /** Function calling evaluations */
  FUNCTION = "FUNCTION",
  /** Image/vision evaluations */
  IMAGE = "IMAGE",
  /** Safety and content moderation evaluations */
  SAFETY = "SAFETY",
  /** Text quality evaluations */
  TEXT = "TEXT"
}

/**
 * String similarity comparison methods.
 * Used for text comparison and matching evaluations.
 */
enum Comparator {
  /** Cosine similarity based on vector representations */
  COSINE = "CosineSimilarity",
  /** Normalized Levenshtein (edit distance) similarity */
  LEVENSHTEIN = "NormalisedLevenshteinSimilarity",
  /** Jaro-Winkler similarity (optimized for short strings) */
  JARO_WINKLER = "JaroWincklerSimilarity",
  /** Jaccard index (set-based similarity) */
  JACCARD = "JaccardSimilarity",
  /** Sørensen-Dice coefficient (set overlap) */
  SORENSEN_DICE = "SorensenDiceSimilarity"
}

/**
 * Output types for evaluation results
 */
enum OutputType {
  SCORE = "score",
  BOOLEAN = "boolean",
  JSON = "json",
  TEXT = "text"
}

/**
 * Execution mode for local/cloud evaluation routing
 */
enum ExecutionMode {
  LOCAL = "local",
  CLOUD = "cloud",
  HYBRID = "hybrid"
}

/**
 * Configuration options for the Evaluator class.
 * API keys can be provided here or via environment variables.
 *
 * @example
 * ```typescript
 * const config: EvaluatorConfig = {
 *   fiApiKey: 'your-api-key',
 *   fiSecretKey: 'your-secret-key',
 *   timeout: 300,
 *   maxWorkers: 8
 * };
 * ```
 */
interface EvaluatorConfig {
  /** Future AGI API key (or use FI_API_KEY env var) */
  fiApiKey?: string;
  /** Future AGI secret key (or use FI_SECRET_KEY env var) */
  fiSecretKey?: string;
  /** Base URL for API requests (optional, for custom deployments) */
  fiBaseUrl?: string;
  /** Request timeout in seconds (default: 200) */
  timeout?: number;
  /** Maximum queue size for batch operations */
  maxQueue?: number;
  /** Maximum concurrent workers for parallel execution (default: 8) */
  maxWorkers?: number;
  /**
   * Overall poll deadline in seconds for `evaluate()` calls with `isAsync`
   * omitted (default: 600). Must be a finite number greater than 0, otherwise
   * the constructor throws `EVALUATION_CONFIG_INVALID`. A per-call
   * `EvaluateOptions.pollTimeout` overrides it.
   */
  pollTimeout?: number;
  /** Langfuse secret key for observability integration */
  langfuseSecretKey?: string;
  /** Langfuse public key for observability integration */
  langfusePublicKey?: string;
  /** Langfuse host URL (default: cloud.langfuse.com) */
  langfuseHost?: string;
}

/**
 * Options for individual evaluation calls.
 * These override the Evaluator's default configuration.
 *
 * @example
 * ```typescript
 * const options: EvaluateOptions = {
 *   modelName: 'gpt-4o',
 *   customEvalName: 'my-eval-run',
 *   isAsync: true
 * };
 * ```
 */
interface EvaluateOptions {
  /** Request timeout in seconds (overrides Evaluator config) */
  timeout?: number;
  /** Model to use for LLM-based evaluations (e.g., 'gpt-4o', 'claude-3-sonnet') */
  modelName?: string;
  /** Custom name for this evaluation run (for tracking/logging) */
  customEvalName?: string;
  /** Enable OpenTelemetry tracing for this evaluation */
  traceEval?: boolean;
  /** Platform for logging results ('langfuse') */
  platform?: string;
  /**
   * Sends `is_async` to the backend.
   *
   * When omitted (the default): every call, a single row or a batch, is
   * submitted once with `is_async: true` and an `Idempotency-Key` header.
   * Each returned row is polled (2 s backoff growing to 10 s, one deadline of
   * `pollTimeout` seconds, default 600, for the whole call). `evaluate()`
   * resolves to the same `BatchRunResult` shape a blocking request gives,
   * rows in input order, each record mapped exactly as the blocking parser
   * maps it (the polled id fills a missing `eval_id`). A row still running
   * at the deadline comes back failed with no output, its `eval_id`, and a
   * `reason` saying it timed out after that many seconds and naming the
   * `eval_id`, so it can be fetched later with `Evaluator.getExecution(id)`;
   * the batch `status` is then `'incomplete'`. The submission is never re-sent.
   *
   * `false`: one blocking request, as before, with an `Idempotency-Key` header.
   *
   * `true`: one request, as before, with an `Idempotency-Key` header. Every
   * `evaluate()` POST carries a fresh key; GET polls carry none. Explicit
   * `true` does not poll or return a handle: a pending row comes back with reason
   * `'EVALUATION_RESULT_INVALID'` and no `eval_id`, and the batch status is
   * `'incomplete'`. To receive a pollable handle, use `Evaluator.submit()`
   * instead, then call `Execution.wait()`.
   */
  isAsync?: boolean;
  /**
   * Overall poll deadline in seconds for this call when `isAsync` is omitted;
   * overrides `EvaluatorConfig.pollTimeout` (default 600). Must be a finite
   * number greater than 0, otherwise `evaluate()` rejects with
   * `EVALUATION_CONFIG_INVALID`. Not used when `isAsync` is set.
   */
  pollTimeout?: number;
  /** Enable error localization to identify specific failure points */
  errorLocalizer?: boolean;
  /** Eval-specific configuration, e.g. { k: 3 } for retrieval metrics (recall_at_k, precision_at_k, ndcg_at_k) */
  evalConfig?: Record<string, any>;
}

/**
 * Input data for pipeline evaluation.
 * Flexible structure to accommodate various ML pipeline outputs.
 *
 * @example
 * ```typescript
 * const pipelineData: PipelineEvalData = {
 *   input: 'user query',
 *   output: 'model response',
 *   context: 'retrieved context',
 *   latency: 0.5
 * };
 * ```
 */
interface PipelineEvalData {
  /** Dynamic key-value pairs for pipeline data */
  [key: string]: any;
}

/**
 * Result from pipeline evaluation.
 * Contains aggregated metrics and per-sample results.
 *
 * @example
 * ```typescript
 * const result: PipelineResult = {
 *   overall_score: 0.87,
 *   metrics: { accuracy: 0.92, relevance: 0.85 },
 *   samples: [...]
 * };
 * ```
 */
interface PipelineResult {
  /** Dynamic key-value pairs for pipeline results */
  [key: string]: any;
}

/**
 * Result from local or hybrid evaluation.
 * Tracks which metrics ran locally vs cloud and any errors.
 *
 * @example
 * ```typescript
 * const result: LocalEvaluationResult = {
 *   results: { eval_results: [...] },
 *   executedLocally: ['contains', 'is_json'],
 *   executedCloud: ['groundedness'],
 *   errors: []
 * };
 * ```
 */
interface LocalEvaluationResult {
  /** Evaluation results matching BatchRunResult format */
  results: BatchRunResult;
  /** Names of metrics that executed locally */
  executedLocally: string[];
  /** Names of metrics that executed via cloud API */
  executedCloud: string[];
  /** Any errors encountered during evaluation */
  errors: Array<{ metric: string; error: string }>;
}

/**
 * Configuration for local LLM (Ollama).
 * Used to configure the OllamaLLM client for local inference.
 *
 * @example
 * ```typescript
 * const config: LocalLLMConfig = {
 *   model: 'llama3.2',
 *   baseUrl: 'http://localhost:11434',
 *   temperature: 0.0,
 *   maxTokens: 1024,
 *   timeout: 120
 * };
 * ```
 */
interface LocalLLMConfig {
  /** Model name/identifier (e.g., 'llama3.2', 'mistral', 'phi3') */
  model: string;
  /** Ollama server URL (default: 'http://localhost:11434') */
  baseUrl: string;
  /** Sampling temperature (0.0 = deterministic, higher = more random) */
  temperature: number;
  /** Maximum tokens in generated response */
  maxTokens: number;
  /** Request timeout in seconds */
  timeout: number;
}

/**
 * Result from LLM-as-judge evaluation.
 * Returned by OllamaLLM.judge() for local LLM-based evaluations.
 *
 * @example
 * ```typescript
 * const result: JudgeResult = {
 *   score: 0.85,
 *   passed: true,
 *   reason: 'Response is factually accurate and well-structured',
 *   raw_response: '{"score": 0.85, ...}'
 * };
 * ```
 */
interface JudgeResult {
  /** Evaluation score from 0.0 to 1.0 */
  score: number;
  /** Whether the evaluation passed (typically score >= 0.5) */
  passed: boolean;
  /** Human-readable explanation of the judgment */
  reason: string;
  /** Raw LLM response before parsing (for debugging) */
  raw_response?: string;
}

// Re-export EvalTemplate from templates.ts so existing tests importing it
// from this module continue to resolve.
export type { EvalTemplate } from './templates.js';

export {
    ConfigParam,
    ConfigPossibleValues,
    DatapointFieldAnnotation,
    EvalResultMetric,
    EvalResult,
    BatchRunResult,
    RequiredKeys,
    EvalTags,
    Comparator,
    OutputType,
    ExecutionMode,
    EvaluatorConfig,
    EvaluateOptions,
    PipelineEvalData,
    PipelineResult,
    LocalEvaluationResult,
    LocalLLMConfig,
    JudgeResult
}