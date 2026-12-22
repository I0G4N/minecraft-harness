/**
 * Shared AF_UNIX IPC and model-provider bootstrap for Pi harness extensions.
 *
 * Reads a single JSON bootstrap payload from the one-shot inherited pipe FD
 * HARNESS_PI_BOOTSTRAP_FD, caches it in process memory (globalThis symbol) so
 * Pi `new_session` rotations can re-register the provider without ever writing
 * `models.json` to disk, closes the FD, and removes the env var immediately.
 *
 * All model traffic (`mcproxy` provider) and tool-bridge RPCs flow exclusively
 * over AF_UNIX sockets gated by kernel SO_PEERCRED + per-run Bearer tokens.
 */

import fs from "node:fs";
import http from "node:http";
import { Readable } from "node:stream";

import { normalizeContext, openAICompletionsApi } from "@earendil-works/pi-ai";

const BOOTSTRAP_SYMBOL = Symbol.for("__mc_harness_pi_bootstrap__");

function readBootstrapOnce() {
	const existing = globalThis[BOOTSTRAP_SYMBOL];
	if (existing && typeof existing === "object") {
		return existing;
	}
	const fdValue = process.env.HARNESS_PI_BOOTSTRAP_FD;
	if (!fdValue) {
		return null;
	}
	const fd = Number(fdValue);
	let raw = "";
	try {
		if (Number.isInteger(fd) && fd >= 0) {
			raw = fs.readFileSync(fd, "utf8").trim();
		}
	} catch (_error) {
		raw = "";
	} finally {
		if (Number.isInteger(fd) && fd >= 0) {
			try {
				fs.closeSync(fd);
			} catch (_error) {
				// already closed
			}
		}
		delete process.env.HARNESS_PI_BOOTSTRAP_FD;
	}
	if (!raw) {
		return null;
	}
	let parsed = null;
	try {
		parsed = JSON.parse(raw);
	} catch (_error) {
		return null;
	}
	if (!parsed || typeof parsed !== "object") {
		return null;
	}
	globalThis[BOOTSTRAP_SYMBOL] = parsed;
	return parsed;
}

export function getBootstrap() {
	return readBootstrapOnce();
}

function collectHeaders(input, initHeaders) {
	const out = {};
	const addFrom = (source) => {
		if (!source) {
			return;
		}
		if (typeof source.forEach === "function") {
			source.forEach((value, key) => {
				out[String(key).toLowerCase()] = String(value);
			});
			return;
		}
		if (Array.isArray(source)) {
			for (const pair of source) {
				if (Array.isArray(pair) && pair.length >= 2) {
					out[String(pair[0]).toLowerCase()] = String(pair[1]);
				}
			}
			return;
		}
		if (typeof source === "object") {
			for (const [key, value] of Object.entries(source)) {
				if (value !== undefined) {
					out[String(key).toLowerCase()] = String(value);
				}
			}
		}
	};
	if (typeof Request !== "undefined" && input instanceof Request) {
		addFrom(input.headers);
	}
	addFrom(initHeaders);
	return out;
}

async function normalizeBody(input, init) {
	let body = init && init.body !== undefined ? init.body : undefined;
	if (body === undefined && typeof Request !== "undefined" && input instanceof Request) {
		if (input.body !== null) {
			return Buffer.from(await input.arrayBuffer());
		}
		return null;
	}
	if (body === undefined || body === null) {
		return null;
	}
	if (typeof body === "string") {
		return Buffer.from(body, "utf8");
	}
	if (Buffer.isBuffer(body)) {
		return body;
	}
	if (ArrayBuffer.isView(body)) {
		return Buffer.from(body.buffer, body.byteOffset, body.byteLength);
	}
	if (body instanceof ArrayBuffer) {
		return Buffer.from(body);
	}
	if (typeof URLSearchParams !== "undefined" && body instanceof URLSearchParams) {
		return Buffer.from(body.toString(), "utf8");
	}
	if (typeof body[Symbol.asyncIterator] === "function") {
		const chunks = [];
		for await (const chunk of body) {
			chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
		}
		return Buffer.concat(chunks);
	}
	return Buffer.from(String(body), "utf8");
}

function makeAbortError(signal) {
	if (signal && signal.reason !== undefined) {
		return signal.reason;
	}
	const err = new Error("The operation was aborted");
	err.name = "AbortError";
	return err;
}

export function createUnixProxyFetch(socketPath) {
	const keepAliveAgent = new http.Agent({
		keepAlive: true,
		maxSockets: 4,
		maxFreeSockets: 2,
		keepAliveMsecs: 30000,
	});
	return async function unixProxyFetch(input, init = {}) {
		const urlString =
			typeof input === "string"
				? input
				: input instanceof URL
					? input.toString()
					: input && typeof input.url === "string"
						? input.url
						: String(input);
		const parsed = new URL(urlString);
		const method = (
			(init && init.method) ||
			(typeof Request !== "undefined" && input instanceof Request ? input.method : "GET")
		).toUpperCase();
		const signal =
			(init && init.signal) ||
			(typeof Request !== "undefined" && input instanceof Request ? input.signal : undefined);

		if (signal && signal.aborted) {
			throw makeAbortError(signal);
		}

		const headers = collectHeaders(input, init && init.headers);
		if (!headers.host) {
			headers.host = parsed.host || "mcproxy.invalid";
		}
		const bodyBuffer = await normalizeBody(input, init);
		if (bodyBuffer !== null) {
			headers["content-length"] = String(bodyBuffer.byteLength);
			delete headers["transfer-encoding"];
		}

		return await new Promise((resolve, reject) => {
			let settled = false;
			let req = null;

			const cleanupAbort = () => {
				if (signal) {
					signal.removeEventListener("abort", onAbort);
				}
			};
			const onAbort = () => {
				const reason = makeAbortError(signal);
				if (req) {
					req.destroy(reason);
				}
				if (!settled) {
					settled = true;
					cleanupAbort();
					reject(reason);
				}
			};

			if (signal) {
				if (signal.aborted) {
					reject(makeAbortError(signal));
					return;
				}
				signal.addEventListener("abort", onAbort, { once: true });
			}

			req = http.request(
				{
					socketPath,
					path: `${parsed.pathname}${parsed.search}`,
					method,
					headers,
					agent: keepAliveAgent,
				},
				(res) => {
					if (settled) {
						res.resume();
						return;
					}
					settled = true;
					cleanupAbort();
					const responseHeaders = new Headers();
					for (const [key, value] of Object.entries(res.headers)) {
						if (value === undefined) {
							continue;
						}
						if (Array.isArray(value)) {
							for (const entry of value) {
								responseHeaders.append(key, entry);
							}
						} else {
							responseHeaders.set(key, value);
						}
					}
					const status = res.statusCode || 500;
					const statusText = res.statusMessage || "";
					const nullBody = status === 204 || status === 205 || status === 304 || method === "HEAD";
					if (nullBody) {
						res.resume();
					}
					const responseBody = nullBody ? null : Readable.toWeb(res);
					resolve(new Response(responseBody, { status, statusText, headers: responseHeaders }));
				},
			);

			req.on("error", (err) => {
				if (!settled) {
					settled = true;
					cleanupAbort();
					reject(err);
				}
			});

			if (bodyBuffer !== null && bodyBuffer.byteLength > 0) {
				req.end(bodyBuffer);
			} else {
				req.end();
			}
		});
	};
}

export function registerProxyProvider(pi) {
	const bootstrap = getBootstrap();
	if (!bootstrap || !bootstrap.proxy_socket || !bootstrap.proxy_token || !bootstrap.model) {
		return null;
	}
	const model = bootstrap.model;
	const proxyFetch = createUnixProxyFetch(bootstrap.proxy_socket);
	pi.registerProvider("mcproxy", {
		baseUrl: model.baseUrl || "http://mcproxy.invalid/v1",
		apiKey: bootstrap.proxy_token,
		api: model.api || "openai-completions",
		models: [model],
		streamSimple: (targetModel, context, options) =>
			openAICompletionsApi().streamSimple(targetModel, context, {
				...options,
				fetch: proxyFetch,
			}),
	});
	return {
		model,
		apiKey: bootstrap.proxy_token,
		fetchFn: proxyFetch,
		streamSimple: (targetModel, context, options) =>
			openAICompletionsApi().streamSimple(targetModel, context, options),
		normalizeContext,
	};
}

const bridgeAgents = new Map();
function getBridgeAgent(socketPath) {
	let agent = bridgeAgents.get(socketPath);
	if (!agent) {
		agent = new http.Agent({
			keepAlive: true,
			maxSockets: 4,
			maxFreeSockets: 2,
			keepAliveMsecs: 30000,
		});
		bridgeAgents.set(socketPath, agent);
	}
	return agent;
}

export async function callBridge(toolName, args, label = "tool") {
	const bootstrap = getBootstrap();
	const socketPath = bootstrap && typeof bootstrap.bridge_socket === "string" ? bootstrap.bridge_socket : "";
	const token = bootstrap && typeof bootstrap.bridge_token === "string" ? bootstrap.bridge_token : "";
	if (!socketPath || !token) {
		throw new Error(`${label} tools are not configured for this runner`);
	}
	const bodyBuffer = Buffer.from(
		JSON.stringify({ tool: toolName, arguments: args ?? {} }),
		"utf8",
	);
	let statusCode = 0;
	let rawBody = "";
	try {
		const response = await new Promise((resolve, reject) => {
			const req = http.request(
				{
					socketPath,
					path: "/tool",
					method: "POST",
					agent: getBridgeAgent(socketPath),
					headers: {
						host: "mcbridge.invalid",
						"content-type": "application/json",
						"content-length": String(bodyBuffer.byteLength),
						authorization: `Bearer ${token}`,
					},
				},
				(res) => {
					const chunks = [];
					res.on("data", (chunk) => chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)));
					res.on("end", () => {
						resolve({
							statusCode: res.statusCode || 0,
							body: Buffer.concat(chunks).toString("utf8"),
						});
					});
					res.on("error", reject);
				},
			);
			req.on("error", reject);
			req.end(bodyBuffer);
		});
		statusCode = response.statusCode;
		rawBody = response.body;
	} catch (_error) {
		throw new Error(`${label} tool bridge is unreachable`);
	}

	let payload = null;
	try {
		payload = JSON.parse(rawBody);
	} catch (_error) {
		throw new Error(`${label} tool bridge returned an invalid response`);
	}
	if (statusCode < 200 || statusCode >= 300 || !payload || payload.ok !== true) {
		const message =
			payload && typeof payload.error === "string"
				? payload.error
				: `${label} tool call failed`;
		throw new Error(message);
	}
	return payload;
}
