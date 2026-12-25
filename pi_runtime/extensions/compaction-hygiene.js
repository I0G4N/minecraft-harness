/**
 * Compaction hygiene helpers for Pi agent runners.
 *
 * Pi's default compaction feeds the previous summary back into each new
 * compaction call and monotonically accumulates every read/written/edited file
 * path across the session. Over long runs with large context windows, summaries
 * snowball with obsolete temporary paths, superseded steps, and stale warnings.
 *
 * Registering `session_before_compact` lets us bound `preparation.fileOps` and
 * `preparation.previousSummary` in place while letting Pi execute its native
 * compaction pipeline (preserving mcproxy auth, retries, streaming, telemetry).
 */

import fs from "node:fs";
import path from "node:path";

export const MAX_PREVIOUS_SUMMARY_CHARS = 14000;
export const HEAD_KEEP_CHARS = 5000;
export const TAIL_KEEP_CHARS = 8500;
// Default 0: prune stale thinking ONLY at compaction boundaries (zero KV-cache
// penalty) and never retroactively mutate mid-epoch reasoning_content (which
// busts prefix KV cache and violates DeepSeek intra-user-turn interleaved CoT).
export const REASONING_PRUNE_STRIDE = 0;
export const KEEP_RECENT_REASONING_TURNS = 4;
export const MAX_READ_FILES = 16;
export const MAX_MODIFIED_FILES = 24;
export const HYGIENE_MARKER = "<!-- compaction-hygiene:start -->";
export const HYGIENE_END_MARKER = "<!-- compaction-hygiene:end -->";
export const TELEMETRY_MARKER = "<!-- run-telemetry:start -->";
export const TELEMETRY_END_MARKER = "<!-- run-telemetry:end -->";
export const TELEMETRY_FILENAME = "compaction_telemetry.json";
export const EXEC_TELEMETRY_FILENAME = "exec_telemetry.json";
export const MAX_RECENT_DURATIONS = 64;

const MAX_ACTIVE_EXECS = 64;
const MAX_TELEMETRY_EPOCHS = 8;
const SHORT_EXEC_MS = 5000;
const BASH_MC_EXEC_RE = /\bmc\s+(?:exec|submit)\b/;
const BASH_BOT_CHAT_RE = /\bbot\.chat\s*\(/;
const EXEC_FAILURE_TEXT_RE = /(?:^|\n)(?:Status:\s*(?:failed|timed_out)|Error:\s)/;
const EXEC_TIMEOUT_TEXT_RE = /(?:^|\n)Status:\s*timed_out\b/;
const MEMORY_PATH_RE = /(?:^|\/)memory\//;
const READ_FILES_BLOCK_RE = /<read-files>[\s\S]*?<\/read-files>/gi;
const MODIFIED_FILES_BLOCK_RE = /<modified-files>[\s\S]*?<\/modified-files>/gi;
const HYGIENE_BLOCK_RE =
	/\n*<!-- compaction-hygiene:start -->[\s\S]*?<!-- compaction-hygiene:end -->/g;
const TELEMETRY_BLOCK_RE =
	/\n*<!-- run-telemetry:start -->[\s\S]*?<!-- run-telemetry:end -->/g;
const LEGACY_HYGIENE_LINE_RE =
	/\n*<!-- compaction-hygiene -->\nKeep the updated summary concise[^\n]*/g;
const OMITTED_BANNER = "\n\n[... earlier superseded summary history omitted to prevent bloat ...]\n\n";
const HYGIENE_INSTRUCTION =
	`${HYGIENE_MARKER}\n` +
	"Keep the updated summary concise (under ~10,000 characters): drop superseded steps, " +
	"resolved errors, and obsolete temporary coordinates/rules. Preserve these sections: " +
	"(1) Overall Goal & Phase, (2) Permanent Lessons & Constraints (separate verified " +
	"invariants from temporary workarounds or re-evaluable negative assumptions—re-check " +
	"early 'unavailable' conclusions when conditions change; drop any stale self-imposed " +
	"limit that contradicts documented tool or runtime behavior; preserve durable verified " +
	"facts, persistent locations/coordinates, and reusable module interfaces across " +
	"compactions rather than letting short-term tactical churn overwrite them), (3) Reusable Helpers & Shared " +
	"Files (paths under ~/memory/team/ and ~/memory/private/; promote proven helpers into " +
	"reusable files), (4) Current Blockers / Repeated Failures (audit elapsed time, exec " +
	"duration, and chat overhead vs. progress; retire workarounds or stale assumptions that " +
	"stopped advancing the objective), and (5) Current State, Inventory/Locations & Immediate " +
	"Next Steps (prioritize the highest-leverage structural fix or phase transition).\n" +
	`${HYGIENE_END_MARKER}`;

function safeNowMs(nowFn) {
	try {
		const value = Number(nowFn());
		return Number.isFinite(value) && value >= 0 ? value : Date.now();
	} catch {
		return Date.now();
	}
}

function nonNegInt(value, fallback = 0) {
	const num = Number(value);
	return Number.isFinite(num) && num >= 0 ? Math.floor(num) : fallback;
}

function setBoundedMap(map, key, value, maxSize) {
	if (map.has(key)) {
		map.delete(key);
	}
	map.set(key, value);
	while (map.size > maxSize) {
		const oldestKey = map.keys().next().value;
		map.delete(oldestKey);
	}
}

function sanitizeDurations(raw) {
	if (!Array.isArray(raw)) {
		return [];
	}
	return raw
		.map((v) => Number(v))
		.filter((v) => Number.isFinite(v) && v >= 0)
		.slice(-MAX_RECENT_DURATIONS);
}

function formatSec(ms) {
	const s = Math.max(0, Number(ms) || 0) / 1000;
	return s >= 100 ? `${Math.round(s)}s` : `${s.toFixed(1)}s`;
}

export function formatRunTelemetryBlock(telemetry, nowMs = Date.now()) {
	const data = telemetry && typeof telemetry === "object" ? telemetry : {};
	const currentMs = Number.isFinite(Number(nowMs)) ? Number(nowMs) : Date.now();
	const startedAtMs = Number.isFinite(Number(data.startedAtMs)) ? Number(data.startedAtMs) : currentMs;
	const elapsedMin = Math.max(0, Math.round((currentMs - startedAtMs) / 60000));
	const compactionNum = nonNegInt(data.compactionCount, 0);
	const execCalls = nonNegInt(data.execCalls, 0);
	const shortExecCalls = nonNegInt(data.shortExecCalls, 0);
	const execErrors = nonNegInt(data.execErrors, 0);
	const execTimeouts = nonNegInt(data.execTimeouts, 0);
	const totalDurationMs = nonNegInt(data.totalDurationMs, 0);
	const recentDurations = sanitizeDurations(data.recentDurationsMs);
	const chatExecCalls = nonNegInt(data.chatExecCalls, 0);
	const chatSentCount = nonNegInt(data.chatSentCount, 0);
	const deathCount = nonNegInt(data.deathCount, 0);
	const timeoutPart = execTimeouts > 0 ? `; timeouts: ${execTimeouts}` : "";
	const execSummary =
		execCalls === 0
			? "execs 0"
			: `execs ${execCalls} (short <5s: ${shortExecCalls}, ${Math.round((100 * shortExecCalls) / execCalls)}%; errors: ${execErrors}${timeoutPart})`;
	const parts = [`elapsed ${elapsedMin}m`, `compaction #${compactionNum}`, execSummary];
	if (execCalls > 0 && (recentDurations.length > 0 || totalDurationMs > 0)) {
		const avgMs =
			totalDurationMs > 0
				? totalDurationMs / execCalls
				: recentDurations.reduce((a, b) => a + b, 0) / recentDurations.length;
		if (recentDurations.length > 0) {
			const sorted = [...recentDurations].sort((a, b) => a - b);
			const mid = Math.floor(sorted.length / 2);
			const medMs =
				sorted.length % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
			parts.push(`dur med ${formatSec(medMs)}, avg ${formatSec(avgMs)}`);
		} else {
			parts.push(`dur avg ${formatSec(avgMs)}`);
		}
	}
	if (execCalls > 0 && chatExecCalls > 0 && chatSentCount > 0) {
		parts.push(
			`chat: ${Math.min(100, Math.round((100 * chatExecCalls) / execCalls))}% of execs (${chatSentCount} msgs)`,
		);
	} else if (execCalls > 0 && chatExecCalls > 0) {
		parts.push(`chat: ${Math.min(100, Math.round((100 * chatExecCalls) / execCalls))}% of execs`);
	} else if (chatSentCount > 0) {
		parts.push(`chat: ${chatSentCount} msgs`);
	}
	if (deathCount > 0) {
		parts.push(`deaths: ${deathCount}`);
	}
	return (
		`${TELEMETRY_MARKER}\n` +
		`[Session clock: ${parts.join(" | ")}]\n` +
		`${TELEMETRY_END_MARKER}`
	);
}

function createTelemetryTracker({ stateRoot = null, now = Date.now } = {}) {
	const root = typeof stateRoot === "string" && stateRoot.trim() ? stateRoot.trim() : null;
	const filePath = root ? path.join(root, TELEMETRY_FILENAME) : null;
	const extFilePath = root ? path.join(root, EXEC_TELEMETRY_FILENAME) : null;

	const defaultState = () => ({
		startedAtMs: safeNowMs(now),
		compactionCount: 0,
		execCalls: 0,
		shortExecCalls: 0,
		execErrors: 0,
		execTimeouts: 0,
		totalDurationMs: 0,
		recentDurationsMs: [],
		chatExecCalls: 0,
		chatSentCount: 0,
		deathCount: 0,
		lastCompactionAtMs: null,
	});

	let state = defaultState();

	const readExternalExecTelemetry = () => {
		if (!extFilePath) {
			return null;
		}
		try {
			const raw = fs.readFileSync(extFilePath, "utf8");
			const parsed = JSON.parse(raw);
			if (parsed && typeof parsed === "object") {
				return {
					execCalls: nonNegInt(parsed.execCalls, 0),
					shortExecCalls: nonNegInt(parsed.shortExecCalls, 0),
					execErrors: nonNegInt(parsed.execErrors, 0),
					execTimeouts: nonNegInt(parsed.execTimeouts, 0),
					totalDurationMs: nonNegInt(parsed.totalDurationMs, 0),
					recentDurationsMs: sanitizeDurations(parsed.recentDurationsMs),
					chatExecCalls: nonNegInt(parsed.chatExecCalls, 0),
					chatSentCount: nonNegInt(parsed.chatSentCount, 0),
					deathCount: nonNegInt(parsed.deathCount, 0),
				};
			}
		} catch {
			/* optional authoritative telemetry file may not exist */
		}
		return null;
	};

	const persist = () => {
		if (!filePath) {
			return;
		}
		try {
			fs.mkdirSync(path.dirname(filePath), { recursive: true });
			const tmpPath = `${filePath}.tmp.${process.pid}`;
			fs.writeFileSync(tmpPath, JSON.stringify(state) + "\n", "utf8");
			fs.renameSync(tmpPath, filePath);
		} catch {
			/* telemetry persistence is best-effort and must never disrupt compaction */
		}
	};

	const load = () => {
		if (!filePath) {
			return state;
		}
		try {
			const raw = fs.readFileSync(filePath, "utf8");
			const parsed = JSON.parse(raw);
			if (parsed && typeof parsed === "object") {
				const startedAtMs = Number(parsed.startedAtMs);
				const lastCompact = Number(parsed.lastCompactionAtMs);
				state = {
					startedAtMs: Number.isFinite(startedAtMs) && startedAtMs >= 0 ? startedAtMs : safeNowMs(now),
					compactionCount: nonNegInt(parsed.compactionCount, 0),
					execCalls: nonNegInt(parsed.execCalls, 0),
					shortExecCalls: nonNegInt(parsed.shortExecCalls, 0),
					execErrors: nonNegInt(parsed.execErrors, 0),
					execTimeouts: nonNegInt(parsed.execTimeouts, 0),
					totalDurationMs: nonNegInt(parsed.totalDurationMs, 0),
					recentDurationsMs: sanitizeDurations(parsed.recentDurationsMs),
					chatExecCalls: nonNegInt(parsed.chatExecCalls, 0),
					chatSentCount: nonNegInt(parsed.chatSentCount, 0),
					deathCount: nonNegInt(parsed.deathCount, 0),
					lastCompactionAtMs: Number.isFinite(lastCompact) && lastCompact >= 0 ? lastCompact : null,
				};
				return state;
			}
		} catch {
			/* missing or corrupt telemetry file initializes cleanly */
		}
		state = defaultState();
		persist();
		return state;
	};

	load();

	return {
		load,
		snapshot: () => {
			const ext = readExternalExecTelemetry();
			const merged = { ...state, recentDurationsMs: [...state.recentDurationsMs] };
			if (ext && (ext.execCalls > 0 || ext.chatSentCount > 0 || ext.deathCount > 0)) {
				if (ext.execCalls > 0) {
					merged.execCalls = ext.execCalls;
					merged.shortExecCalls = ext.shortExecCalls;
					merged.execErrors = ext.execErrors;
					merged.execTimeouts = ext.execTimeouts;
					merged.totalDurationMs = ext.totalDurationMs;
					merged.recentDurationsMs = [...ext.recentDurationsMs];
					merged.chatExecCalls = ext.chatExecCalls;
				}
				merged.chatSentCount = ext.chatSentCount;
				merged.deathCount = ext.deathCount;
			}
			return merged;
		},
		recordExec(durationMs, isError, { hasChat = false, isTimeout = false } = {}) {
			state.execCalls += 1;
			if (Number.isFinite(durationMs) && durationMs >= 0) {
				const rounded = Math.round(durationMs);
				state.totalDurationMs += rounded;
				state.recentDurationsMs.push(rounded);
				if (state.recentDurationsMs.length > MAX_RECENT_DURATIONS) {
					state.recentDurationsMs.splice(0, state.recentDurationsMs.length - MAX_RECENT_DURATIONS);
				}
				if (durationMs < SHORT_EXEC_MS) {
					state.shortExecCalls += 1;
				}
			}
			if (isError) {
				state.execErrors += 1;
			}
			if (isTimeout) {
				state.execTimeouts += 1;
			}
			if (hasChat) {
				state.chatExecCalls += 1;
			}
			persist();
		},
		recordCompaction(atMs) {
			state.compactionCount += 1;
			state.lastCompactionAtMs = Number.isFinite(atMs) ? atMs : safeNowMs(now);
			persist();
		},
	};
}

function resultTextContainsRegex(content, regex) {
	if (typeof content === "string") {
		return regex.test(content);
	}
	if (Array.isArray(content)) {
		for (const part of content) {
			if (
				part &&
				typeof part === "object" &&
				part.type === "text" &&
				typeof part.text === "string" &&
				regex.test(part.text)
			) {
				return true;
			}
		}
	}
	return false;
}

function resultTextContainsExecFailure(content) {
	return resultTextContainsRegex(content, EXEC_FAILURE_TEXT_RE);
}

function resultTextContainsExecTimeout(content) {
	return resultTextContainsRegex(content, EXEC_TIMEOUT_TEXT_RE);
}

function touchRecent(list, path) {
	const existing = list.indexOf(path);
	if (existing !== -1) {
		list.splice(existing, 1);
	}
	list.push(path);
}

function collectSliceFileOps(messages, out) {
	if (!Array.isArray(messages)) {
		return;
	}
	for (const msg of messages) {
		if (!msg || typeof msg !== "object" || msg.role !== "assistant") {
			continue;
		}
		if (!Array.isArray(msg.content)) {
			continue;
		}
		for (const block of msg.content) {
			if (!block || typeof block !== "object" || block.type !== "toolCall") {
				continue;
			}
			const args = block.arguments;
			const filePath = args && typeof args === "object" ? args.path : undefined;
			if (typeof filePath !== "string" || !filePath) {
				continue;
			}
			if (block.name === "read") {
				touchRecent(out.read, filePath);
			} else if (block.name === "write") {
				touchRecent(out.written, filePath);
			} else if (block.name === "edit") {
				touchRecent(out.edited, filePath);
			}
		}
	}
}

function capPrioritizingMemory(recentPaths, preservedMemoryPaths, limit) {
	const uniqueRecent = [];
	for (const p of recentPaths) {
		touchRecent(uniqueRecent, p);
	}
	const memoryPaths = [];
	const otherPaths = [];
	for (const p of preservedMemoryPaths) {
		if (MEMORY_PATH_RE.test(p)) {
			touchRecent(memoryPaths, p);
		}
	}
	for (const p of uniqueRecent) {
		if (MEMORY_PATH_RE.test(p)) {
			touchRecent(memoryPaths, p);
		} else {
			touchRecent(otherPaths, p);
		}
	}
	const keptMemory = memoryPaths.slice(-limit);
	const remaining = Math.max(0, limit - keptMemory.length);
	const keptOther = remaining > 0 ? otherPaths.slice(-remaining) : [];
	return [...keptMemory, ...keptOther];
}

function replaceSetContents(target, values) {
	if (!(target instanceof Set)) {
		return;
	}
	target.clear();
	for (const value of values) {
		target.add(value);
	}
}

function sanitizeFileOps(preparation) {
	const fileOps = preparation.fileOps;
	if (!fileOps || typeof fileOps !== "object") {
		return { readCount: 0, modifiedCount: 0 };
	}
	const hasReadSet = fileOps.read instanceof Set;
	const hasWrittenSet = fileOps.written instanceof Set;
	const hasEditedSet = fileOps.edited instanceof Set;
	if (!hasReadSet && !hasWrittenSet && !hasEditedSet) {
		return { readCount: 0, modifiedCount: 0 };
	}

	const sliceOps = { read: [], written: [], edited: [] };
	collectSliceFileOps(preparation.messagesToSummarize, sliceOps);
	collectSliceFileOps(preparation.turnPrefixMessages, sliceOps);

	const preservedMemoryModified = [];
	const writtenOrigin = new Set(sliceOps.written);
	if (hasWrittenSet) {
		for (const p of fileOps.written) {
			if (typeof p === "string" && MEMORY_PATH_RE.test(p)) {
				preservedMemoryModified.push(p);
				writtenOrigin.add(p);
			}
		}
	}
	if (hasEditedSet) {
		for (const p of fileOps.edited) {
			if (typeof p === "string" && MEMORY_PATH_RE.test(p)) {
				preservedMemoryModified.push(p);
			}
		}
	}

	const sliceModified = [];
	for (const p of sliceOps.written) {
		touchRecent(sliceModified, p);
	}
	for (const p of sliceOps.edited) {
		touchRecent(sliceModified, p);
	}
	const boundedModified = capPrioritizingMemory(
		sliceModified,
		preservedMemoryModified,
		MAX_MODIFIED_FILES,
	);
	const modifiedSet = new Set(boundedModified);

	const preservedMemoryRead = [];
	if (hasReadSet) {
		for (const p of fileOps.read) {
			if (typeof p === "string" && MEMORY_PATH_RE.test(p) && !modifiedSet.has(p)) {
				preservedMemoryRead.push(p);
			}
		}
	}
	const sliceReadOnly = sliceOps.read.filter((p) => !modifiedSet.has(p));
	const boundedRead = capPrioritizingMemory(
		sliceReadOnly,
		preservedMemoryRead,
		MAX_READ_FILES,
	);

	const boundedWritten = [];
	const boundedEdited = [];
	for (const p of boundedModified) {
		if (writtenOrigin.has(p)) {
			boundedWritten.push(p);
		} else {
			boundedEdited.push(p);
		}
	}

	replaceSetContents(fileOps.read, boundedRead);
	replaceSetContents(fileOps.written, boundedWritten);
	replaceSetContents(fileOps.edited, boundedEdited);
	return { readCount: boundedRead.length, modifiedCount: boundedModified.length };
}

function sanitizePreviousSummary(preparation, { telemetryBlock = "" } = {}) {
	const willSummarizeHistory =
		Array.isArray(preparation.messagesToSummarize) &&
		preparation.messagesToSummarize.length > 0;
	const raw = typeof preparation.previousSummary === "string" ? preparation.previousSummary : "";
	let cleaned = raw
		.replace(READ_FILES_BLOCK_RE, "")
		.replace(MODIFIED_FILES_BLOCK_RE, "")
		.replace(HYGIENE_BLOCK_RE, "")
		.replace(TELEMETRY_BLOCK_RE, "")
		.replace(LEGACY_HYGIENE_LINE_RE, "")
		.trim()
		.replace(/\n{3,}/g, "\n\n");

	if (!cleaned) {
		if (!willSummarizeHistory) {
			if (typeof preparation.previousSummary === "string") {
				preparation.previousSummary = "";
			}
			return 0;
		}
		const updated = ["(No prior summary yet.)", telemetryBlock, HYGIENE_INSTRUCTION]
			.filter(Boolean)
			.join("\n\n");
		preparation.previousSummary = updated;
		return updated.length;
	}
	if (cleaned.length > MAX_PREVIOUS_SUMMARY_CHARS) {
		cleaned = boundPreviousSummary(cleaned, MAX_PREVIOUS_SUMMARY_CHARS);
	}
	const updated = willSummarizeHistory
		? [cleaned, telemetryBlock, HYGIENE_INSTRUCTION].filter(Boolean).join("\n\n")
		: cleaned;
	preparation.previousSummary = updated;
	return updated.length;
}

export function sanitizeCompactionPreparation(preparation, options = {}) {
	if (!preparation || typeof preparation !== "object") {
		return { readCount: 0, modifiedCount: 0, summaryChars: 0 };
	}
	const { readCount, modifiedCount } = sanitizeFileOps(preparation);
	const summaryChars = sanitizePreviousSummary(preparation, options);
	return { readCount, modifiedCount, summaryChars };
}

export const COMPACTION_SYSTEM_PROMPT =
	"You are a concise context summarization assistant. Produce a single structured checkpoint summary following the exact format requested. Do not call tools or continue the conversation.";

function stripSummaryMarkers(raw) {
	const text = typeof raw === "string" ? raw : "";
	return text
		.replace(READ_FILES_BLOCK_RE, "")
		.replace(MODIFIED_FILES_BLOCK_RE, "")
		.replace(HYGIENE_BLOCK_RE, "")
		.replace(TELEMETRY_BLOCK_RE, "")
		.replace(LEGACY_HYGIENE_LINE_RE, "")
		.trim()
		.replace(/\n{3,}/g, "\n\n");
}

function buildTaggedCompactionFetch(baseFetch) {
	if (typeof baseFetch !== "function") {
		return undefined;
	}
	return async function compactionTaggedFetch(input, init = {}) {
		const nextHeaders = new Headers(init && init.headers ? init.headers : undefined);
		nextHeaders.set("x-mc-request-purpose", "compaction");
		return baseFetch(input, { ...init, headers: nextHeaders });
	};
}

export function buildCompactionModel(model, { compactionReasoningEffort = "low" } = {}) {
	const effort =
		typeof compactionReasoningEffort === "string"
			? compactionReasoningEffort.trim().toLowerCase()
			: "low";
	const copy = { ...model };
	const useThinking =
		Boolean(model && model.reasoning === true) &&
		effort !== "" &&
		effort !== "off" &&
		effort !== "none" &&
		effort !== "disabled";
	if (useThinking) {
		copy.reasoning = true;
		const sp =
			copy.samplingParams && typeof copy.samplingParams === "object"
				? { ...copy.samplingParams }
				: {};
		sp.thinking = { type: "enabled" };
		sp.reasoning_effort = effort;
		copy.samplingParams = sp;
		return copy;
	}
	copy.reasoning = false;
	if (copy.samplingParams && typeof copy.samplingParams === "object") {
		const sp = { ...copy.samplingParams };
		delete sp.reasoning_effort;
		if (sp.thinking && typeof sp.thinking === "object") {
			sp.thinking = { type: "disabled" };
		}
		copy.samplingParams = sp;
	}
	return copy;
}

function stripThinkingBlocks(msg) {
	if (!msg || typeof msg !== "object" || msg.role !== "assistant" || !Array.isArray(msg.content)) {
		return null;
	}
	const hasThinking = msg.content.some(
		(block) => block && typeof block === "object" && block.type === "thinking",
	);
	if (!hasThinking) {
		return null;
	}
	const kept = msg.content.filter(
		(block) => !(block && typeof block === "object" && block.type === "thinking"),
	);
	const hasMeaningfulContent = kept.some(
		(block) =>
			block &&
			typeof block === "object" &&
			(block.type === "toolCall" ||
				(block.type === "text" && typeof block.text === "string" && block.text.trim().length > 0)),
	);
	if (!hasMeaningfulContent) {
		return null;
	}
	return { ...msg, content: kept };
}

/**
 * Strip stale `thinking` blocks from older assistant messages in a
 * KV-cache-friendly, block-aligned fashion:
 *   1. Immediately after compaction, assistant messages carried over from
 *      before the compaction summary (`timestamp <= first.timestamp`) lose
 *      their stale thinking blocks at zero prefix-cache penalty.
 *   2. Within the active epoch, thinking is pruned only in fixed multiples of
 *      `stride` once more than `keepRecent` epoch assistant messages exist,
 *      keeping the prompt prefix stable between block boundaries.
 * Never mutates the input array or message objects.
 */
export function pruneStaleThinkingMessages(
	messages,
	{ stride = REASONING_PRUNE_STRIDE, keepRecent = KEEP_RECENT_REASONING_TURNS } = {},
) {
	if (!Array.isArray(messages) || messages.length <= 1) {
		return { messages, prunedCount: 0 };
	}
	const first = messages[0];
	const isCompactionEpoch = Boolean(first && typeof first === "object" && first.role === "compactionSummary");
	const compactTs = isCompactionEpoch ? Number(first.timestamp) : Number.NaN;
	const indicesToPrune = new Set();
	const epochAssistantIndices = [];

	for (let i = 1; i < messages.length; i += 1) {
		const msg = messages[i];
		if (!msg || typeof msg !== "object" || msg.role !== "assistant") {
			continue;
		}
		const msgTs = Number(msg.timestamp);
		if (
			isCompactionEpoch &&
			Number.isFinite(compactTs) &&
			Number.isFinite(msgTs) &&
			msgTs <= compactTs
		) {
			indicesToPrune.add(i);
		} else {
			epochAssistantIndices.push(i);
		}
	}

	const safeKeep = Math.max(0, Number(keepRecent) || 0);
	const safeStride = Math.max(0, Math.floor(Number(stride) || 0));
	const eligible = Math.max(0, epochAssistantIndices.length - safeKeep);
	const blockPruneCount = safeStride > 0 ? Math.floor(eligible / safeStride) * safeStride : 0;
	for (let j = 0; j < blockPruneCount; j += 1) {
		indicesToPrune.add(epochAssistantIndices[j]);
	}

	if (indicesToPrune.size === 0) {
		return { messages, prunedCount: 0 };
	}

	let nextMessages = null;
	let prunedCount = 0;
	for (const idx of indicesToPrune) {
		const stripped = stripThinkingBlocks(messages[idx]);
		if (stripped) {
			if (nextMessages === null) {
				nextMessages = [...messages];
			}
			nextMessages[idx] = stripped;
			prunedCount += 1;
		}
	}
	return nextMessages === null
		? { messages, prunedCount: 0 }
		: { messages: nextMessages, prunedCount };
}

function extractResponseText(content) {
	if (typeof content === "string") {
		return content;
	}
	if (!Array.isArray(content)) {
		return "";
	}
	return content
		.filter((part) => part && typeof part === "object" && part.type === "text" && typeof part.text === "string")
		.map((part) => part.text)
		.join("");
}

function formatBoundedFileOperations(fileOps) {
	if (!fileOps || typeof fileOps !== "object") {
		return { block: "", readFiles: [], modifiedFiles: [] };
	}
	const readSet = fileOps.read instanceof Set ? fileOps.read : new Set();
	const writtenSet = fileOps.written instanceof Set ? fileOps.written : new Set();
	const editedSet = fileOps.edited instanceof Set ? fileOps.edited : new Set();
	const modifiedSet = new Set([...writtenSet, ...editedSet]);
	const readFiles = [...readSet].filter((p) => typeof p === "string" && !modifiedSet.has(p)).sort();
	const modifiedFiles = [...modifiedSet].filter((p) => typeof p === "string").sort();
	const parts = [];
	if (readFiles.length > 0) {
		parts.push(`<read-files>\n${readFiles.join("\n")}\n</read-files>`);
	}
	if (modifiedFiles.length > 0) {
		parts.push(`<modified-files>\n${modifiedFiles.join("\n")}\n</modified-files>`);
	}
	return {
		block: parts.length > 0 ? `\n\n${parts.join("\n\n")}` : "",
		readFiles,
		modifiedFiles,
	};
}

export function buildStructuredCompactionPrompt(conversationText, previousSummary = "", telemetryBlock = "") {
	const sections = [`<conversation>\n${conversationText}\n</conversation>`];
	if (previousSummary) {
		sections.push(`<previous-summary>\n${previousSummary}\n</previous-summary>`);
	}
	if (telemetryBlock) {
		sections.push(telemetryBlock);
	}
	sections.push(
		"Produce a concise, updated checkpoint summary (under ~10,000 characters). " +
		"Drop superseded steps, resolved errors, and obsolete temporary values/locations. " +
		"Preserve exact paths, helper names, identifiers, and error messages. " +
		"Use this EXACT 5-section format:\n\n" +
		"## (1) Overall Goal & Phase\n" +
		"[Active objective and current phase]\n\n" +
		"## (2) Permanent Lessons & Constraints\n" +
		"- [Separate verified invariants from temporary workarounds or re-evaluable negative assumptions—re-check early 'unavailable' conclusions when conditions change; preserve durable verified facts, persistent locations/coordinates, and reusable module interfaces across compactions rather than letting short-term tactical churn overwrite them]\n\n" +
		"## (3) Reusable Helpers & Shared Files\n" +
		"- [Reusable helper paths under ~/memory/team/ and ~/memory/private/; promote proven helpers into reusable files]\n\n" +
		"## (4) Current Blockers / Repeated Failures\n" +
		"- [Audit elapsed time, exec duration, deaths, and chat overhead vs. progress; retire workarounds or stale assumptions that stopped advancing the objective]\n\n" +
		"## (5) Current State & Immediate Next Steps\n" +
		"- [Current inventory/state/locations, active background tasks, and highest-leverage next step]",
	);
	return sections.join("\n\n");
}

function boundPreviousSummary(cleanedPrev, maxChars = MAX_PREVIOUS_SUMMARY_CHARS) {
	if (typeof cleanedPrev !== "string" || cleanedPrev.length <= maxChars) {
		return cleanedPrev || "";
	}
	// Preserve all 5 structured sections proportionally rather than head+tail
	// slicing out middle sections (Permanent Lessons & Reusable Helpers).
	const headingRe = /^## \(\d+\) [^\n]+$/gm;
	const matches = [...cleanedPrev.matchAll(headingRe)];
	if (matches.length >= 3) {
		const sections = [];
		const preamble = cleanedPrev.slice(0, matches[0].index).trim();
		for (let i = 0; i < matches.length; i += 1) {
			const start = matches[i].index;
			const end = i + 1 < matches.length ? matches[i + 1].index : cleanedPrev.length;
			sections.push(cleanedPrev.slice(start, end).trim());
		}
		const sep = "\n\n";
		const preambleBudget = preamble ? Math.min(preamble.length, 600) : 0;
		const overhead = sep.length * sections.length + (preambleBudget ? preambleBudget + sep.length : 0);
		const remainingBudget = Math.max(500, maxChars - overhead);
		const perSectionFloor = Math.floor(remainingBudget / sections.length);
		const trimmed = sections.map((sec) => {
			if (sec.length <= perSectionFloor) return sec;
			const firstNl = sec.indexOf("\n");
			const header = firstNl >= 0 ? sec.slice(0, firstNl + 1) : "";
			const body = firstNl >= 0 ? sec.slice(firstNl + 1) : sec;
			const note = "\n[... section trimmed ...]";
			const allow = Math.max(80, perSectionFloor - header.length - note.length);
			return `${header}${body.slice(0, allow).trimEnd()}${note}`;
		});
		const parts = preambleBudget ? [preamble.slice(0, preambleBudget), ...trimmed] : trimmed;
		const joined = parts.join(sep);
		if (joined.length <= maxChars) return joined;
		return joined.slice(0, maxChars);
	}
	return `${cleanedPrev.slice(0, HEAD_KEEP_CHARS).trimEnd()}${OMITTED_BANNER}${cleanedPrev.slice(-TAIL_KEEP_CHARS).trimStart()}`;
}

export async function runStructuredCompaction({
	preparation,
	model,
	apiKey,
	fetchFn = null,
	signal = undefined,
	telemetryBlock = "",
	compactionReasoningEffort = "low",
	streamSimple = null,
	normalizeContextFn = null,
	convertToLlmFn = null,
	serializeConversationFn = null,
} = {}) {
	if (!preparation || typeof preparation !== "object" || !model || !preparation.firstKeptEntryId) {
		return undefined;
	}
	sanitizeCompactionPreparation(preparation, { telemetryBlock });
	const allMessages = [
		...(Array.isArray(preparation.messagesToSummarize) ? preparation.messagesToSummarize : []),
		...(Array.isArray(preparation.turnPrefixMessages) ? preparation.turnPrefixMessages : []),
	];
	if (allMessages.length === 0) {
		return undefined;
	}
	let convertFn = convertToLlmFn;
	let serializeFn = serializeConversationFn;
	let streamFn = streamSimple;
	let normalizeFn = normalizeContextFn;
	if (!convertFn || !serializeFn) {
		const agentMod = await import("@earendil-works/pi-coding-agent");
		convertFn = convertFn || agentMod.convertToLlm;
		serializeFn = serializeFn || agentMod.serializeConversation;
	}
	if (!streamFn || !normalizeFn) {
		const aiMod = await import("@earendil-works/pi-ai/compat");
		streamFn = streamFn || ((targetModel, ctx, opts) => aiMod.openAICompletionsApi().streamSimple(targetModel, ctx, opts));
		normalizeFn = normalizeFn || aiMod.normalizeContext;
	}

	const cleanedPrev = stripSummaryMarkers(preparation.previousSummary);
	const boundedPrev = boundPreviousSummary(cleanedPrev, MAX_PREVIOUS_SUMMARY_CHARS);

	const llmMessages = convertFn(allMessages);
	const conversationText = serializeFn(llmMessages);
	const userPrompt = buildStructuredCompactionPrompt(conversationText, boundedPrev, telemetryBlock);
	const summaryModel = buildCompactionModel(model, { compactionReasoningEffort });
	const taggedFetch = buildTaggedCompactionFetch(fetchFn);
	const options = {
		apiKey,
		signal,
		cacheRetention: "none",
		...(taggedFetch ? { fetch: taggedFetch } : {}),
	};
	const rawContext = {
		systemPrompt: COMPACTION_SYSTEM_PROMPT,
		messages: [
			{
				role: "user",
				content: [{ type: "text", text: userPrompt }],
				timestamp: Date.now(),
			},
		],
	};
	const context = typeof normalizeFn === "function" ? normalizeFn(rawContext) : rawContext;
	const response = await (
		await streamFn(summaryModel, context, options)
	).result();
	if (!response || response.stopReason === "error" || response.stopReason === "length") {
		return undefined;
	}
	if (Array.isArray(response.content) && response.content.some((block) => block && block.type === "toolCall")) {
		return undefined;
	}
	const bodyText = stripSummaryMarkers(extractResponseText(response.content));
	if (!bodyText) {
		return undefined;
	}
	const { block: fileBlock, readFiles, modifiedFiles } = formatBoundedFileOperations(preparation.fileOps);
	const summaryParts = [bodyText];
	if (telemetryBlock) {
		summaryParts.push(telemetryBlock);
	}
	const summary = summaryParts.join("\n\n") + fileBlock;
	return {
		summary,
		firstKeptEntryId: preparation.firstKeptEntryId,
		tokensBefore: preparation.tokensBefore,
		usage: response.usage,
		details: { readFiles, modifiedFiles },
	};
}

export function registerCompactionHygiene(
	pi,
	{ stateRoot = null, now = Date.now, compactionClient = null } = {},
) {
	const tracker = createTelemetryTracker({ stateRoot, now });
	const activeExecStarts = new Map();
	const telemetryByEpoch = new Map();

	pi.on("session_start", () => {
		tracker.load();
		activeExecStarts.clear();
		telemetryByEpoch.clear();
		return undefined;
	});

	pi.on("tool_call", (event) => {
		if (!event || typeof event !== "object" || event.toolCallId === undefined) {
			return undefined;
		}
		if (
			event.toolName === "bash" &&
			event.input &&
			typeof event.input.command === "string" &&
			BASH_MC_EXEC_RE.test(event.input.command)
		) {
			setBoundedMap(
				activeExecStarts,
				event.toolCallId,
				{
					startedAt: safeNowMs(now),
					hasChat: BASH_BOT_CHAT_RE.test(event.input.command),
				},
				MAX_ACTIVE_EXECS,
			);
		}
		return undefined;
	});

	pi.on("tool_result", (event) => {
		if (!event || typeof event !== "object" || event.toolCallId === undefined) {
			return undefined;
		}
		if (!activeExecStarts.has(event.toolCallId)) {
			return undefined;
		}
		const entry = activeExecStarts.get(event.toolCallId);
		const startedAt = typeof entry === "object" && entry !== null ? entry.startedAt : Number(entry);
		const hasChat = typeof entry === "object" && entry !== null ? Boolean(entry.hasChat) : false;
		activeExecStarts.delete(event.toolCallId);
		const wallSeconds = Number(event.structuredContent?.wall_time_seconds);
		const durationMs = Number.isFinite(wallSeconds) && wallSeconds >= 0
			? wallSeconds * 1000
			: Math.max(0, safeNowMs(now) - startedAt);
		const exitCode = event.structuredContent?.exit_code;
		const isTimeout = resultTextContainsExecTimeout(event.content);
		const isError =
			event.isError === true ||
			(typeof exitCode === "number" && Number.isFinite(exitCode) && exitCode !== 0) ||
			resultTextContainsExecFailure(event.content);
		tracker.recordExec(durationMs, isError, { hasChat, isTimeout });
		return undefined;
	});

	let consecutiveStructuredFailures = 0;

	pi.on("session_before_compact", (event) => {
		if (!event || !event.preparation) {
			return undefined;
		}
		const snap = tracker.snapshot();
		const telemetryBlock = formatRunTelemetryBlock(
			{ ...snap, compactionCount: snap.compactionCount + 1 },
			safeNowMs(now),
		);
		if (compactionClient && compactionClient.model && compactionClient.apiKey) {
			return (async () => {
				try {
					const compaction = await runStructuredCompaction({
						preparation: event.preparation,
						model: compactionClient.model,
						apiKey: compactionClient.apiKey,
						fetchFn: compactionClient.fetchFn ?? null,
						signal: event.signal,
						telemetryBlock,
						streamSimple: compactionClient.streamSimple ?? null,
						normalizeContextFn: compactionClient.normalizeContext ?? null,
						convertToLlmFn: compactionClient.convertToLlm ?? null,
						serializeConversationFn: compactionClient.serializeConversation ?? null,
					});
					if (compaction) {
						consecutiveStructuredFailures = 0;
						return { compaction };
					}
				} catch {
					if (event.signal?.aborted) {
						throw new Error("Compaction aborted");
					}
				}
				consecutiveStructuredFailures += 1;
				// Avoid double-call fallback compaction storms when the provider/proxy
				// is repeatedly failing compaction calls.
				if (consecutiveStructuredFailures >= 2) {
					return { cancel: true };
				}
				const prep = event.preparation;
				if (
					prep.isSplitTurn
					&& (!Array.isArray(prep.messagesToSummarize) || prep.messagesToSummarize.length === 0)
					&& Array.isArray(prep.turnPrefixMessages)
					&& prep.turnPrefixMessages.length > 0
				) {
					prep.messagesToSummarize = [...prep.turnPrefixMessages];
					prep.turnPrefixMessages = [];
					prep.isSplitTurn = false;
				}
				sanitizeCompactionPreparation(prep, { telemetryBlock });
				return undefined;
			})();
		}
		sanitizeCompactionPreparation(event.preparation, { telemetryBlock });
		return undefined;
	});

	pi.on("session_compact", () => {
		tracker.recordCompaction(safeNowMs(now));
		return undefined;
	});

	pi.on("context", (event) => {
		if (!event || !Array.isArray(event.messages) || event.messages.length === 0) {
			return undefined;
		}
		let workingMessages = event.messages;
		let modified = false;
		const first = workingMessages[0];
		if (
			first &&
			typeof first === "object" &&
			first.role === "compactionSummary" &&
			typeof first.summary === "string" &&
			!first.summary.includes(TELEMETRY_MARKER)
		) {
			const epochKey = `compact:${String(first.fromId || first.timestamp || "0")}`;
			let block = telemetryByEpoch.get(epochKey);
			if (!block) {
				block = formatRunTelemetryBlock(tracker.snapshot(), safeNowMs(now));
				setBoundedMap(telemetryByEpoch, epochKey, block, MAX_TELEMETRY_EPOCHS);
			}
			workingMessages = [
				{ ...first, summary: `${first.summary}\n\n${block}` },
				...workingMessages.slice(1),
			];
			modified = true;
		}
		const { messages: prunedMessages, prunedCount } = pruneStaleThinkingMessages(workingMessages);
		if (modified || prunedCount > 0) {
			return { messages: prunedMessages };
		}
		return undefined;
	});
}
