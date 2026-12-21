import { ApiErrorResponseSchema } from "@/schemas/api";
import { z, type ZodType } from "zod";

type HttpMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

type RequestOptions = {
  body?: unknown;
  headers?: HeadersInit;
  signal?: AbortSignal;
  timeoutMs?: number;
  credentials?: RequestCredentials;
  cache?: RequestCache;
  suppressUnauthorizedHandler?: boolean;
  /** Internal: set on the single retry after a successful step-up so it cannot loop. */
  skipStepUp?: boolean;
};

const JSON_CONTENT_TYPE = "application/json";
const EMPTY_RESPONSE_STATUS = new Set([204, 205]);

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: unknown;
  readonly payload: unknown;
  /** Seconds from `Retry-After`, when the server sent one. Never echoed as a retry. */
  readonly retryAfter: number | null;

  constructor(params: {
    message: string;
    status: number;
    code: string;
    details?: unknown;
    payload?: unknown;
    retryAfter?: number | null;
  }) {
    super(params.message);
    this.name = "ApiError";
    this.status = params.status;
    this.code = params.code;
    this.details = params.details;
    this.payload = params.payload;
    this.retryAfter = params.retryAfter ?? null;
  }
}

/**
 * The wait a rate limit names, in seconds. It lives in a header rather than the
 * envelope, so an interface that wants to say how long to wait cannot read it
 * off `details` — and the alternative, showing the raw server message, is the
 * one thing an explained refusal must not do.
 */
function retryAfterSeconds(response: Response): number | null {
  const header = response.headers.get("Retry-After");
  if (header === null) {
    return null;
  }
  const seconds = Number.parseInt(header, 10);
  return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
}

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export const STEP_UP_REQUIRED_CODE = "step_up_required";
export const STEP_UP_UNAVAILABLE_CODE = "step_up_unavailable";
export type StepUpMethod = "password" | "totp" | "oidc";

export type StepUpHandlers = {
  /** Ask the person to re-verify with `methods`; resolve `true` once `/step-up` succeeded, `false` if they gave up. */
  onRequired: (methods: StepUpMethod[]) => Promise<boolean>;
  /** The account holds no factor to re-verify with; tell the person how to get one. */
  onUnavailable: (message: string) => void;
};

let stepUpHandlers: StepUpHandlers | null = null;

/** Registered once by the step-up dialog; every API call shares the one flow. */
export function setStepUpHandlers(handlers: StepUpHandlers | null): void {
  stepUpHandlers = handlers;
}

function stepUpMethodsFrom(details: unknown): StepUpMethod[] {
  const parsed = z
    .object({ details: z.object({ methods: z.array(z.enum(["password", "totp", "oidc"])) }) })
    .safeParse(details);
  return parsed.success ? parsed.data.details.methods : [];
}

export function handleUnauthorizedResponse(response: Pick<Response, "status">): void {
  if (response.status === 401) {
    unauthorizedHandler?.();
  }
}

function isBodyInit(value: unknown): value is BodyInit {
  return (
    typeof value === "string" ||
    value instanceof Blob ||
    value instanceof FormData ||
    value instanceof URLSearchParams ||
    value instanceof ArrayBuffer ||
    ArrayBuffer.isView(value) ||
    value instanceof ReadableStream
  );
}

function buildRequestBody(body: unknown): {
  body?: BodyInit;
  contentType?: string;
} {
  if (body === undefined || body === null) {
    return {};
  }
  if (isBodyInit(body)) {
    return { body };
  }
  return {
    body: JSON.stringify(body),
    contentType: JSON_CONTENT_TYPE,
  };
}

async function readJsonPayload(response: Response): Promise<unknown> {
  if (EMPTY_RESPONSE_STATUS.has(response.status)) {
    return undefined;
  }
  const text = await response.text();
  if (!text) {
    return undefined;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return text;
  }
}

function parseApiErrorPayload(payload: unknown): {
  code: string;
  message: string;
  details: unknown;
} {
  const parsed = ApiErrorResponseSchema.safeParse(payload);
  if (!parsed.success) {
    return {
      code: "request_failed",
      message: "Request failed",
      details: payload,
    };
  }

  const error = parsed.data.error;
  const code =
    typeof error.code === "string" && error.code.length > 0 ? error.code : "request_failed";
  const message =
    typeof error.message === "string" && error.message.length > 0
      ? error.message
      : "Request failed";

  return {
    code,
    message,
    details: error,
  };
}

function toRequestFailureError(error: unknown, didTimeOut: boolean): ApiError {
  if (didTimeOut) {
    return new ApiError({
      status: 0,
      code: "timeout",
      message: "Request timed out",
      details: error,
    });
  }
  return new ApiError({
    status: 0,
    code: "network_error",
    message: error instanceof Error ? error.message : "Network request failed",
    details: error,
  });
}

function createRequestAbortState(
  signal?: AbortSignal,
  timeoutMs?: number,
): {
  signal: AbortSignal | undefined;
  didTimeOut: () => boolean;
  cleanup: () => void;
} {
  if (signal?.aborted || timeoutMs === undefined || !Number.isFinite(timeoutMs) || timeoutMs <= 0) {
    return { signal, didTimeOut: () => false, cleanup: () => {} };
  }
  const controller = new AbortController();
  let timedOut = false;
  let onExternalAbort: (() => void) | undefined;
  if (signal) {
    onExternalAbort = () => controller.abort(signal.reason);
    signal.addEventListener("abort", onExternalAbort, { once: true });
  }
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  return {
    signal: controller.signal,
    didTimeOut: () => timedOut,
    cleanup: () => {
      clearTimeout(timeoutId);
      if (signal && onExternalAbort) {
        signal.removeEventListener("abort", onExternalAbort);
      }
    },
  };
}

async function request(
  method: HttpMethod,
  url: string,
  schema: null,
  options?: RequestOptions,
): Promise<void>;
async function request<T>(
  method: HttpMethod,
  url: string,
  schema: ZodType<T>,
  options?: RequestOptions,
): Promise<T>;
async function request<T>(
  method: HttpMethod,
  url: string,
  schema: ZodType<T> | null,
  options?: RequestOptions,
): Promise<T | void> {
  const requestBody = buildRequestBody(options?.body);
  const headers = new Headers(options?.headers);
  if (requestBody.contentType && !headers.has("Content-Type")) {
    headers.set("Content-Type", requestBody.contentType);
  }
  if (!headers.has("Accept")) {
    headers.set("Accept", JSON_CONTENT_TYPE);
  }

  const abortState = createRequestAbortState(options?.signal, options?.timeoutMs);
  let response: Response;
  let payload: unknown;
  try {
    try {
      response = await fetch(url, {
        method,
        body: requestBody.body,
        headers,
        signal: abortState.signal,
        credentials: options?.credentials ?? "same-origin",
        cache: options?.cache,
      });
    } catch (error) {
      throw toRequestFailureError(error, abortState.didTimeOut());
    }

    if (response.status === 401 && !options?.suppressUnauthorizedHandler) {
      unauthorizedHandler?.();
    }

    try {
      payload = await readJsonPayload(response);
    } catch (error) {
      throw toRequestFailureError(error, abortState.didTimeOut());
    }
  } finally {
    abortState.cleanup();
  }

  if (!response.ok) {
    const parsedError = parseApiErrorPayload(payload);
    // A sensitive mutation wants a recent re-verification: run the shared
    // step-up flow once and replay the very same request, so callers see
    // either their result or a plain error - never the interruption.
    if (response.status === 403 && stepUpHandlers && !options?.skipStepUp) {
      if (parsedError.code === STEP_UP_REQUIRED_CODE) {
        const verified = await stepUpHandlers.onRequired(stepUpMethodsFrom(parsedError.details));
        if (verified) {
          return request(method, url, schema as ZodType<T>, { ...options, skipStepUp: true });
        }
      } else if (parsedError.code === STEP_UP_UNAVAILABLE_CODE) {
        stepUpHandlers.onUnavailable(parsedError.message);
      }
    }
    throw new ApiError({
      status: response.status,
      code: parsedError.code,
      message: parsedError.message,
      details: parsedError.details,
      payload,
      retryAfter: retryAfterSeconds(response),
    });
  }

  if (schema === null) {
    return undefined;
  }

  const parsed = schema.safeParse(payload);
  if (!parsed.success) {
    if (import.meta.env.DEV) {
      console.error("Zod schema mismatch for %s %s", method, url, parsed.error.format(), payload);
    }
    throw new ApiError({
      status: response.status,
      code: "invalid_response_schema",
      message: "Response schema mismatch",
      details: parsed.error.format(),
      payload,
    });
  }

  return parsed.data;
}

export function get<T>(
  url: string,
  schema: ZodType<T>,
  options?: RequestOptions,
): Promise<T> {
  return request("GET", url, schema, options);
}

export function post<T>(
  url: string,
  schema: ZodType<T>,
  options?: RequestOptions,
): Promise<T> {
  return request("POST", url, schema, options);
}

export function patch<T>(
  url: string,
  schema: ZodType<T>,
  options?: RequestOptions,
): Promise<T> {
  return request("PATCH", url, schema, options);
}

export function put<T>(
  url: string,
  schema: ZodType<T>,
  options?: RequestOptions,
): Promise<T> {
  return request("PUT", url, schema, options);
}

export function del(
  url: string,
  options?: RequestOptions,
): Promise<void>;
export function del<T>(
  url: string,
  schema: ZodType<T>,
  options?: RequestOptions,
): Promise<T>;
export function del<T>(
  url: string,
  schemaOrOptions?: ZodType<T> | RequestOptions,
  maybeOptions?: RequestOptions,
): Promise<T | void> {
  if (schemaOrOptions instanceof z.ZodType) {
    return request("DELETE", url, schemaOrOptions, maybeOptions);
  }
  return request("DELETE", url, null, schemaOrOptions);
}
