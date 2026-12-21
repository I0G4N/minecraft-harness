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

export const MAX_PREVIOUS_SUMMARY_CHARS = 10000;
export const HEAD_KEEP_CHARS = 2500;
export const TAIL_KEEP_CHARS = 7000;
export const MAX_READ_FILES = 16;
export const MAX_MODIFIED_FILES = 24;
export const HYGIENE_MARKER = "<!-- compaction-hygiene:start -->";
export const HYGIENE_END_MARKER = "<!-- compaction-hygiene:end -->";

const MEMORY_PATH_RE = /(?:^|\/)memory\//;
const READ_FILES_BLOCK_RE = /<read-files>[\s\S]*?<\/read-files>/gi;
const MODIFIED_FILES_BLOCK_RE = /<modified-files>[\s\S]*?<\/modified-files>/gi;
const HYGIENE_BLOCK_RE =
	/\n*<!-- compaction-hygiene:start -->[\s\S]*?<!-- compaction-hygiene:end -->/g;
const LEGACY_HYGIENE_LINE_RE =
	/\n*<!-- compaction-hygiene -->\nKeep the updated summary concise[^\n]*/g;
const OMITTED_BANNER = "\n\n[... earlier superseded summary history omitted to prevent bloat ...]\n\n";
const HYGIENE_INSTRUCTION =
	`${HYGIENE_MARKER}\n` +
	"Keep the updated summary concise (under ~8,000 characters): consolidate and drop " +
	"superseded intermediate steps, resolved temporary errors, and obsolete temporary " +
	"coordinates/rules. Preserve these sections clearly: (1) Overall Goal & Phase, " +
	"(2) Permanent Lessons & Constraints, (3) Reusable Helpers & Shared Files " +
	"(paths under ~/memory/team/ and ~/memory/private/), (4) Current Blockers / " +
	"Repeated Failures, and (5) Current State, Inventory/Locations & Immediate Next Steps.\n" +
	`${HYGIENE_END_MARKER}`;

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

function sanitizePreviousSummary(preparation) {
	if (typeof preparation.previousSummary !== "string" || !preparation.previousSummary.trim()) {
		return 0;
	}
	let cleaned = preparation.previousSummary
		.replace(READ_FILES_BLOCK_RE, "")
		.replace(MODIFIED_FILES_BLOCK_RE, "")
		.replace(HYGIENE_BLOCK_RE, "")
		.replace(LEGACY_HYGIENE_LINE_RE, "")
		.trim()
		.replace(/\n{3,}/g, "\n\n");

	if (!cleaned) {
		preparation.previousSummary = "";
		return 0;
	}
	if (cleaned.length > MAX_PREVIOUS_SUMMARY_CHARS) {
		const head = cleaned.slice(0, HEAD_KEEP_CHARS).trimEnd();
		const tail = cleaned.slice(-TAIL_KEEP_CHARS).trimStart();
		cleaned = `${head}${OMITTED_BANNER}${tail}`;
	}
	const willSummarizeHistory =
		Array.isArray(preparation.messagesToSummarize) &&
		preparation.messagesToSummarize.length > 0;
	const updated = willSummarizeHistory
		? `${cleaned}\n\n${HYGIENE_INSTRUCTION}`
		: cleaned;
	preparation.previousSummary = updated;
	return updated.length;
}

export function sanitizeCompactionPreparation(preparation) {
	if (!preparation || typeof preparation !== "object") {
		return { readCount: 0, modifiedCount: 0, summaryChars: 0 };
	}
	const { readCount, modifiedCount } = sanitizeFileOps(preparation);
	const summaryChars = sanitizePreviousSummary(preparation);
	return { readCount, modifiedCount, summaryChars };
}

export function registerCompactionHygiene(pi) {
	pi.on("session_before_compact", (event) => {
		if (event && event.preparation) {
			sanitizeCompactionPreparation(event.preparation);
		}
		return undefined;
	});
}
