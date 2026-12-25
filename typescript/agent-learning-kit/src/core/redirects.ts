/**
 * Redirect rules shared by every request that carries the API key headers.
 *
 * axios strips only Authorization/Cookie on a cross-origin hop, so
 * X-Api-Key/X-Secret-Key would reach whatever origin a Location header names.
 * Callers therefore send with maxRedirects: 0 and follow a redirect themselves
 * only when its target stays on their own origin (scheme + host + port; an
 * https -> http downgrade on the same host is a different origin).
 *
 * Internal module: not re-exported from core/index.
 */
import type { AxiosResponse } from "axios";

import { UnsafeRedirectError } from "./errors.js";

export const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);
export const MAX_REDIRECTS = 5;

/** scheme+host+port of `url`, or null (every redirect refused) if it has none. */
export function originOf(url: string): string | null {
    try {
        const origin = new URL(url).origin;
        return origin && origin !== "null" ? origin : null;
    } catch {
        return null;
    }
}

export function isRedirectStatus(status: unknown): status is number {
    return typeof status === "number" && REDIRECT_STATUSES.has(status);
}

export function locationHeader(response: AxiosResponse): string | undefined {
    const headers: any = response?.headers;
    const value = typeof headers?.get === "function" ? headers.get("location") : (headers?.location ?? headers?.Location);
    return typeof value === "string" && value.length > 0 ? value : undefined;
}

/**
 * What an error may say about a URL: its origin (scheme://host:port), or just
 * its scheme when it has no origin (data:, javascript:, ...). Never the path,
 * query or userinfo, which can carry tokens.
 */
export function displayOrigin(url: URL): string {
    return url.origin && url.origin !== "null" ? url.origin : url.protocol;
}

/**
 * Resolves a redirect target against the URL just requested. Throws
 * UnsafeRedirectError, before anything is sent to the target, when the
 * Location is not a valid URL, when the target leaves `origin`, or when
 * `hops` redirects have already been followed. Messages name origins only.
 */
export function sameOriginTarget(
    status: number,
    location: string,
    currentUrl: string,
    origin: string | null,
    hops: number
): URL {
    let target: URL;
    try {
        target = new URL(location, currentUrl);
    } catch {
        throw new UnsafeRedirectError(
            `Refused to follow an HTTP ${status} redirect: its Location header is not a valid URL.`,
            status,
            null
        );
    }
    const targetOrigin = displayOrigin(target);
    if (origin === null || target.origin !== origin) {
        throw new UnsafeRedirectError(
            `Refused to follow an HTTP ${status} redirect to ${targetOrigin}: ` +
                `it leaves ${origin ?? "the client's origin"}, and the client's API keys ` +
                `(X-Api-Key, X-Secret-Key) would be sent with it.`,
            status,
            targetOrigin
        );
    }
    if (hops >= MAX_REDIRECTS) {
        throw new UnsafeRedirectError(
            `Refused to follow an HTTP ${status} redirect within ${targetOrigin}: more than ${MAX_REDIRECTS} redirects.`,
            status,
            targetOrigin
        );
    }
    return target;
}
