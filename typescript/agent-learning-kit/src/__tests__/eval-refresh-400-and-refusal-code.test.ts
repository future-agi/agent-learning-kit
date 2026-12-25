import { Evaluator } from "../evaluator";

describe("ALK TS eval refresh 400 no-retry and refusal_code exposure", () => {
    test("_refreshEvalExecution does not retry a definitive HTTP 400", async () => {
        const evaluator = new Evaluator({
            fiApiKey: "k",
            fiSecretKey: "s",
            fiBaseUrl: "http://127.0.0.1:9",
            retryAttempts: 3,
            retryDelay: 10,
        } as any);
        let calls = 0;
        (evaluator as any)._axiosInstance = {
            request: jest.fn(async () => {
                calls += 1;
                return {
                    status: 400,
                    statusText: "Bad Request",
                    data: { status: false, message: "Evaluation not found." },
                    config: { url: "http://127.0.0.1:9/sdk/api/v1/eval-result/" },
                };
            }),
        };

        await expect(evaluator.getExecution("bad-id")).rejects.toThrow("EVALUATION_REQUEST_FAILED");
        expect(calls).toBe(1);
    });

    test("_refreshEvalExecution exposes refusal_code from server error_code", async () => {
        const evaluator = new Evaluator({
            fiApiKey: "k",
            fiSecretKey: "s",
            fiBaseUrl: "http://127.0.0.1:9",
        } as any);
        (evaluator as any)._axiosInstance = {
            request: jest.fn(async () => ({
                status: 200,
                statusText: "OK",
                data: {
                    status: true,
                    result: {
                        eval_status: "completed",
                        result: {
                            name: "tone",
                            output: 0.9,
                            runtime: 1,
                            output_type: "score",
                            eval_id: "eval-123",
                            error_code: "input_too_large_not_sent",
                            skipped_step: "not_stored",
                        },
                    },
                },
            })),
        };

        const exec = await evaluator.getExecution("eval-123");
        expect(exec.status).toBe("completed");
        expect(exec.result?.refusal_code).toBe("input_too_large_not_sent");
        expect(exec.result?.skipped_step).toBe("not_stored");
    });
});
