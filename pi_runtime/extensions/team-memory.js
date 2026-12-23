/**
 * Domain-neutral persistent shared-memory hooks for multi-agent Pi runners.
 *
 * Provides two cache-friendly mechanisms when shared memory is enabled:
 *   1. Epoch-frozen shared-memory snapshot injection via the `context` hook:
 *      on the initial user message or right after compaction, injects a compact
 *      directory index of `~/memory/team/` plus the contents of `PINNED.md`
 *      (size-capped). The rendered block is cached per epoch so `messages[0]`
 *      remains byte-for-byte identical until the next compaction, preserving
 *      prompt KV-cache hits while keeping durable notes visible across
 *      compactions without mutating session history.
 *   2. One-line external-change hint via `tool_call` / `tool_result`:
 *      tracks file `(size, mtimeMs)` under the shared memory root and appends
 *      a single short metadata line to the next tool result when another
 *      process updates shared files (suppressing self-writes and clearing on
 *      reads).
 */

import fs from "node:fs";
import path from "node:path";

export const PINNED_FILENAME = "PINNED.md";
export const MAX_PINNED_CHARS = 6000;
export const MAX_INDEX_FILES = 24;
export const MAX_CODE_INDEX_FILES = 12;
export const MAX_PRIVATE_INDEX_FILES = 12;
export const FRAGMENTED_NO_PINNED_THRESHOLD = 16;
export const MAX_CHANGED_HINT_FILES = 5;
export const MAX_SCAN_ENTRIES = 1024;
export const PINNED_HEAD_CHARS = 2400;
export const PINNED_TAIL_CHARS = 3400;
const MAX_PINNED_READ_BYTES = 262144;
const PINNED_EDGE_READ_BYTES = 131072;
export const TEAM_SNAPSHOT_START = "<shared-memory-snapshot>";
export const TEAM_SNAPSHOT_END = "</shared-memory-snapshot>";
export const PRIVATE_SNAPSHOT_START = "<private-memory-index>";
export const PRIVATE_SNAPSHOT_END = "</private-memory-index>";

const MAX_SNAPSHOT_EPOCHS = 8;
const MAX_ACTIVE_CALLS = 64;
const PINNED_READ_MARGIN_BYTES = 1024;
const CODE_MODULE_RE = /\.(?:m?js|cjs|sh|py)$/i;
const SHARED_NOTE_EXT_RE = /\.(?:md|txt)$/i;
const STAGING_NEW_RE = /^.+\.new(?:\.[^.]+)?$/i;
const BASH_MC_EXEC_RE = /\bmc\s+(?:exec|submit)\b/;
const BASH_WRITE_RE =
	/(?:>|\bmv\b|\bcp\b|\btee\b|\bsed\s+-i|\brm\b|\btouch\b|\bpython\d*\b|\bnode\b|\binstall\b)/;

function safeNowMs(nowFn) {
	try {
		const value = Number(nowFn());
		return Number.isFinite(value) && value >= 0 ? value : Date.now();
	} catch {
		return Date.now();
	}
}

function formatAge(ageMs) {
	const ms = Math.max(0, Number(ageMs) || 0);
	if (ms < 60_000) {
		return "<1m ago";
	}
	if (ms < 120 * 60_000) {
		return `${Math.round(ms / 60_000)}m ago`;
	}
	return `${(ms / 3_600_000).toFixed(1)}h ago`;
}

function shouldSkipName(name) {
	return (
		!name ||
		name.startsWith(".") ||
		name.endsWith(".tmp") ||
		name.endsWith(".swp") ||
		name.endsWith(".bak") ||
		name.endsWith(".part") ||
		name.endsWith("~") ||
		STAGING_NEW_RE.test(name)
	);
}

function formatBytes(bytes) {
	const value = Math.max(0, Number(bytes) || 0);
	if (value < 1024) {
		return `${Math.round(value)}B`;
	}
	return `${(value / 1024).toFixed(1)}KB`;
}

function sortFileEntries(entries) {
	return [...entries].sort((a, b) => {
		const aPinned = a.relPath === PINNED_FILENAME ? 0 : 1;
		const bPinned = b.relPath === PINNED_FILENAME ? 0 : 1;
		if (aPinned !== bPinned) {
			return aPinned - bPinned;
		}
		if (a.mtimeMs !== b.mtimeMs) {
			return b.mtimeMs - a.mtimeMs;
		}
		return a.relPath < b.relPath ? -1 : a.relPath > b.relPath ? 1 : 0;
	});
}

function toPosixRel(relPath) {
	return relPath.split(path.sep).join("/");
}

/**
 * Safely scan `rootDir` up to depth 2 (root + 1 subdir level), skipping
 * symlinks, hidden dotfiles, and temporary swap/replace files.
 */
export function scanTeamMemoryDir(rootDir) {
	const result = new Map();
	if (typeof rootDir !== "string" || !rootDir) {
		return result;
	}
	let rootStat;
	try {
		rootStat = fs.statSync(rootDir);
	} catch (_err) {
		return result;
	}
	if (!rootStat.isDirectory()) {
		return result;
	}

	const scanLevel = (dirPath, prefix, depth) => {
		if (result.size >= MAX_SCAN_ENTRIES) {
			return;
		}
		let dirents;
		try {
			dirents = fs.readdirSync(dirPath, { withFileTypes: true });
		} catch (_err) {
			return;
		}
		dirents.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
		for (const entry of dirents) {
			if (result.size >= MAX_SCAN_ENTRIES) {
				return;
			}
			if (shouldSkipName(entry.name)) {
				continue;
			}
			const fullPath = path.join(dirPath, entry.name);
			let lstat;
			try {
				lstat = fs.lstatSync(fullPath);
			} catch (_err) {
				continue;
			}
			if (lstat.isSymbolicLink()) {
				continue;
			}
			const relPath = prefix ? `${prefix}/${entry.name}` : entry.name;
			if (lstat.isFile()) {
				result.set(relPath, {
					size: Number(lstat.size) || 0,
					mtimeMs: Number(lstat.mtimeMs) || 0,
				});
			} else if (lstat.isDirectory() && depth < 1) {
				scanLevel(fullPath, relPath, depth + 1);
			}
		}
	};

	scanLevel(rootDir, "", 0);
	if (!result.has(PINNED_FILENAME)) {
		const pinnedPath = path.join(rootDir, PINNED_FILENAME);
		try {
			const lstat = fs.lstatSync(pinnedPath);
			if (!lstat.isSymbolicLink() && lstat.isFile()) {
				result.set(PINNED_FILENAME, {
					size: Number(lstat.size) || 0,
					mtimeMs: Number(lstat.mtimeMs) || 0,
				});
			}
		} catch (_err) {
			// PINNED.md absent or unreadable
		}
	}
	return result;
}

function readBoundedNoteContent(rootDir, relPath) {
	const notePath = path.join(rootDir, relPath);
	let lstat;
	try {
		lstat = fs.lstatSync(notePath);
	} catch (_err) {
		return "";
	}
	if (lstat.isSymbolicLink() || !lstat.isFile()) {
		return "";
	}
	const fileSize = Math.max(0, Number(lstat.size) || 0);
	let fd = -1;
	let headText = "";
	let tailText = "";
	let truncatedByBytes = false;
	try {
		fd = fs.openSync(notePath, "r");
		if (fileSize <= MAX_PINNED_READ_BYTES) {
			const buffer = Buffer.alloc(fileSize);
			const bytesRead = fileSize > 0 ? fs.readSync(fd, buffer, 0, fileSize, 0) : 0;
			const full = buffer.subarray(0, bytesRead).toString("utf8").replaceAll("\0", "").trim();
			if (!full) {
				return "";
			}
			if (full.length <= MAX_PINNED_CHARS) {
				return full;
			}
			headText = full.slice(0, PINNED_HEAD_CHARS).trimEnd();
			tailText = full.slice(-PINNED_TAIL_CHARS).trimStart();
		} else {
			truncatedByBytes = true;
			const headBuf = Buffer.alloc(PINNED_EDGE_READ_BYTES);
			const headRead = fs.readSync(fd, headBuf, 0, PINNED_EDGE_READ_BYTES, 0);
			const tailOffset = Math.max(0, fileSize - PINNED_EDGE_READ_BYTES);
			const tailBuf = Buffer.alloc(PINNED_EDGE_READ_BYTES);
			const tailRead = fs.readSync(fd, tailBuf, 0, PINNED_EDGE_READ_BYTES, tailOffset);
			headText = headBuf.subarray(0, headRead).toString("utf8").replaceAll("\0", "").trim().slice(0, PINNED_HEAD_CHARS).trimEnd();
			tailText = tailBuf.subarray(0, tailRead).toString("utf8").replaceAll("\0", "").trim().slice(-PINNED_TAIL_CHARS).trimStart();
		}
	} catch (_err) {
		return "";
	} finally {
		if (fd >= 0) {
			try {
				fs.closeSync(fd);
			} catch (_err) {
				// ignore close errors
			}
		}
	}
	if (!headText && !tailText) {
		return "";
	}
	if (truncatedByBytes || headText.length + tailText.length > 0) {
		return (
			`${headText}\n\n` +
			`[... middle omitted; truncated at ${MAX_PINNED_CHARS} chars; read ~/memory/team/${relPath} for full file ...]\n\n` +
			`${tailText}`
		);
	}
	return headText;
}

/**
 * Build a deterministic snapshot of `~/memory/team/` (directory index +
 * optional size-capped `PINNED.md`). Returns `""` when no files are present.
 */
export function buildTeamMemorySnapshot(rootDir, { nowMs = Date.now() } = {}) {
	const currentNowMs = Number.isFinite(Number(nowMs)) ? Number(nowMs) : Date.now();
	const scanned = scanTeamMemoryDir(rootDir);
	if (scanned.size === 0) {
		return "";
	}
	const entries = sortFileEntries(
		[...scanned.entries()].map(([relPath, meta]) => ({ relPath, ...meta })),
	);
	const lines = [
		TEAM_SNAPSHOT_START,
		`Shared team memory files under ~/memory/team/ (${entries.length} file(s)):`,
	];
	const shown = entries.slice(0, MAX_INDEX_FILES);
	for (const item of shown) {
		lines.push(`- ~/memory/team/${item.relPath} (${formatBytes(item.size)})`);
	}
	const omitted = entries.length - shown.length;
	if (omitted > 0) {
		lines.push(`(+${omitted} more)`);
	}

	const codeEntries = entries.filter((item) => CODE_MODULE_RE.test(item.relPath));
	if (codeEntries.length > 0) {
		const shownCode = codeEntries.slice(0, MAX_CODE_INDEX_FILES);
		lines.push("");
		lines.push(`Shared code modules under ~/memory/team/ (${codeEntries.length} file(s)):`);
		for (const item of shownCode) {
			const age = formatAge(currentNowMs - item.mtimeMs);
			lines.push(`- ~/memory/team/${item.relPath} (${formatBytes(item.size)}, updated ${age})`);
		}
		const omittedCode = codeEntries.length - shownCode.length;
		if (omittedCode > 0) {
			lines.push(`(+${omittedCode} more)`);
		}
	}

	if (scanned.has(PINNED_FILENAME)) {
		const pinned = readBoundedNoteContent(rootDir, PINNED_FILENAME);
		if (pinned) {
			lines.push("");
			lines.push(`Pinned shared memory (~/memory/team/${PINNED_FILENAME}):`);
			lines.push(pinned);
		}
	} else {
		const fallback = entries.find(
			(item) =>
				!item.relPath.includes("/") &&
				SHARED_NOTE_EXT_RE.test(item.relPath) &&
				!CODE_MODULE_RE.test(item.relPath),
		);
		if (fallback) {
			const fallbackContent = readBoundedNoteContent(rootDir, fallback.relPath);
			if (fallbackContent) {
				lines.push("");
				lines.push(`Latest shared note (~/memory/team/${fallback.relPath}):`);
				lines.push(fallbackContent);
			}
		}
		if (entries.length > FRAGMENTED_NO_PINNED_THRESHOLD) {
			lines.push("");
			lines.push(
				`Note: ~/memory/team/${PINNED_FILENAME} is absent while ${entries.length} shared files exist, ` +
				"so only the latest file is auto-shown; keep durable team notes in " +
				`~/memory/team/${PINNED_FILENAME} (or update a few stable files in place) ` +
				"so key context does not age out of this snapshot.",
			);
		}
	}
	lines.push(TEAM_SNAPSHOT_END);
	return lines.join("\n");
}

/**
 * Build a compact directory index of `~/memory/private/` (up to
 * `MAX_PRIVATE_INDEX_FILES` entries ordered by mtime descending). Returns `""`
 * when no files are present.
 */
export function buildPrivateMemoryIndex(privateRootDir, { nowMs = Date.now() } = {}) {
	const currentNowMs = Number.isFinite(Number(nowMs)) ? Number(nowMs) : Date.now();
	const scanned = scanTeamMemoryDir(privateRootDir);
	if (scanned.size === 0) {
		return "";
	}
	const entries = [...scanned.entries()]
		.map(([relPath, meta]) => ({ relPath, ...meta }))
		.sort((a, b) => {
			if (a.mtimeMs !== b.mtimeMs) {
				return b.mtimeMs - a.mtimeMs;
			}
			return a.relPath < b.relPath ? -1 : a.relPath > b.relPath ? 1 : 0;
		});
	const lines = [
		PRIVATE_SNAPSHOT_START,
		`Private memory files under ~/memory/private/ (${entries.length} file(s)):`,
	];
	for (const item of entries.slice(0, MAX_PRIVATE_INDEX_FILES)) {
		lines.push(
			`- ~/memory/private/${item.relPath} (${formatBytes(item.size)}, updated ${formatAge(currentNowMs - item.mtimeMs)})`,
		);
	}
	const omitted = entries.length - MAX_PRIVATE_INDEX_FILES;
	if (omitted > 0) {
		lines.push(`(+${omitted} more)`);
	}
	lines.push(PRIVATE_SNAPSHOT_END);
	return lines.join("\n");
}

/**
 * Return entries added or modified between `prevMap` and `nextMap`.
 */
export function diffSnapshots(prevMap, nextMap) {
	const prev = prevMap instanceof Map ? prevMap : new Map();
	const next = nextMap instanceof Map ? nextMap : new Map();
	const changes = [];
	for (const [relPath, meta] of next.entries()) {
		const old = prev.get(relPath);
		if (!old || old.mtimeMs !== meta.mtimeMs || old.size !== meta.size) {
			changes.push({ relPath, size: meta.size, mtimeMs: meta.mtimeMs });
		}
	}
	return sortFileEntries(changes);
}

/**
 * Format a compact single-line notice for external shared-memory updates.
 */
export function formatExternalChangeHint(changes) {
	if (!Array.isArray(changes) || changes.length === 0) {
		return "";
	}
	const sorted = sortFileEntries(changes);
	const shown = sorted.slice(0, MAX_CHANGED_HINT_FILES);
	const items = shown.map((c) => `${c.relPath} (${formatBytes(c.size)})`).join(", ");
	const omitted = sorted.length - shown.length;
	const extra = omitted > 0 ? ` (+${omitted} more)` : "";
	return `[Note: shared memory updated by teammate: ${items}${extra}]`;
}

function safeRealpathOrResolve(targetPath) {
	const resolved = path.resolve(targetPath);
	const suffix = [];
	let current = resolved;
	while (true) {
		try {
			const real = fs.realpathSync(current);
			return suffix.length > 0 ? path.join(real, ...suffix.reverse()) : real;
		} catch (_err) {
			const parent = path.dirname(current);
			if (!parent || parent === current) {
				return resolved;
			}
			suffix.push(path.basename(current));
			current = parent;
		}
	}
}

/**
 * Resolve a tool-supplied path relative to `teamRoot` (supporting `~/`,
 * absolute paths, and paths relative to `cwd`). Returns `null` if outside
 * `teamRoot`.
 */
export function resolveTeamRelPath(filePath, teamRoot, cwd = process.cwd()) {
	if (typeof filePath !== "string" || !filePath.trim()) {
		return null;
	}
	if (typeof teamRoot !== "string" || !teamRoot.trim()) {
		return null;
	}
	let expanded = filePath.trim();
	if (expanded === "~") {
		expanded = process.env.HOME || expanded;
	} else if (expanded.startsWith("~/")) {
		expanded = path.join(process.env.HOME || "", expanded.slice(2));
	}
	const resolvedInput = path.isAbsolute(expanded)
		? path.resolve(expanded)
		: path.resolve(cwd || process.cwd(), expanded);
	const canonicalRoot = safeRealpathOrResolve(teamRoot);
	const canonicalTarget = safeRealpathOrResolve(resolvedInput);
	const relative = path.relative(canonicalRoot, canonicalTarget);
	if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
		return null;
	}
	return toPosixRel(relative);
}

const BASH_SCRIPT_WRITE_RE =
	/\b(?:write_text|writeFile|appendFile|rename|replace\s*\(|shutil\.|fs\.(?:write|append|rename|unlink|rm|cp|copy))|\.write(?:lines)?\s*\(|\bopen\s*\([^)\n]*,\s*['"][^'"]*[wa+x]/;
const BASH_INLINE_SCRIPT_RE = /\b(?:python\d*\s+-c|node\s+-e)\s+(['"])([\s\S]*?)\1/g;
const BASH_REDIR_TARGET_RE = /(?:^|[\s;|&(])(?:\d*>>?)(?!&)\s*(['"]?)([^\s;|&)'"<>]+)\1/g;
const BASH_TEE_RE = /\btee\b((?:\s+-[a-zA-Z]+|\s+(['"]?)[^\s;|&)'"<>]+\2)*)/g;
const BASH_DEST_CMD_RE = /\b(?:mv|cp|install)\b([^\n;|&]+)/g;
const BASH_MUTATE_CMD_RE = /\b(?:touch|rm|sed)\b([^\n;|&]+)/g;
const BASH_QUOTED_PATH_RE = /(['"])([^'"\n]*memory\/team\/[^'"\n]+)\1/g;

function splitShellAndInterpreterHeredocs(command) {
	const lines = command.split("\n");
	const kept = [];
	const scriptBodies = [];
	let endMarker = null;
	let activeScriptBody = null;
	for (const line of lines) {
		if (endMarker !== null) {
			if (line.trim() === endMarker) {
				if (activeScriptBody !== null) {
					scriptBodies.push(activeScriptBody.join("\n"));
					activeScriptBody = null;
				}
				endMarker = null;
			} else if (activeScriptBody !== null) {
				activeScriptBody.push(line);
			}
			continue;
		}
		kept.push(line);
		const match = line.match(/<<-?\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\1/);
		if (match) {
			endMarker = match[2];
			activeScriptBody = /\b(?:python\d*|node)\b/.test(line) ? [] : null;
		}
	}
	if (activeScriptBody !== null && activeScriptBody.length > 0) {
		scriptBodies.push(activeScriptBody.join("\n"));
	}
	return { stripped: kept.join("\n"), scriptBodies };
}

function stripHeredocBodies(command) {
	return splitShellAndInterpreterHeredocs(command).stripped;
}

function cleanBashCandidate(raw) {
	if (typeof raw !== "string") {
		return "";
	}
	let cleaned = raw.trim();
	if (
		(cleaned.startsWith('"') && cleaned.endsWith('"')) ||
		(cleaned.startsWith("'") && cleaned.endsWith("'"))
	) {
		cleaned = cleaned.slice(1, -1);
	}
	return cleaned.replace(/[;&|)]+$/g, "");
}

function splitShellSegments(command) {
	return command
		.split(/\n|&&|\|\||;/)
		.map((seg) => seg.trim())
		.filter(Boolean);
}

function addResolvedTeamPath(out, candidate, teamMemoryRoot, cwd) {
	const cleaned = cleanBashCandidate(candidate);
	if (!cleaned || cleaned.startsWith("&") || cleaned === "/dev/null" || !cleaned.includes("memory/team/")) {
		return;
	}
	const rel = resolveTeamRelPath(cleaned, teamMemoryRoot, cwd);
	if (rel) {
		out.add(rel);
	}
}

function tokenizeSimpleArgs(argText) {
	const tokens = [];
	const re = /'([^']*)'|"([^"]*)"|(\S+)/g;
	let match;
	while ((match = re.exec(argText)) !== null) {
		tokens.push(match[1] ?? match[2] ?? match[3] ?? "");
	}
	return tokens;
}

/**
 * Extract explicit `memory/team/<relPath>` write targets from a bash command,
 * even when `mc exec` / `mc submit` is chained in the same shell invocation.
 */
export function extractSelfTeamWritePathsFromBash(command, teamMemoryRoot, cwd) {
	const targets = new Set();
	if (typeof command !== "string" || !command || !command.includes("memory/team/")) {
		return targets;
	}
	const { stripped, scriptBodies } = splitShellAndInterpreterHeredocs(command);

	// 1. Redirections (`>`, `>>`) anywhere outside heredoc bodies.
	BASH_REDIR_TARGET_RE.lastIndex = 0;
	let match;
	while ((match = BASH_REDIR_TARGET_RE.exec(stripped)) !== null) {
		addResolvedTeamPath(targets, match[2], teamMemoryRoot, cwd);
	}

	// 2. Command-level writes (`tee`, `mv`, `cp`, `install`, `touch`, `rm`, `sed -i`, inline scripts).
	for (const segment of splitShellSegments(stripped)) {
		if (!segment.includes("memory/team/")) {
			continue;
		}
		BASH_TEE_RE.lastIndex = 0;
		while ((match = BASH_TEE_RE.exec(segment)) !== null) {
			for (const tok of tokenizeSimpleArgs(match[1] || "")) {
				if (tok.startsWith("-")) {
					continue;
				}
				addResolvedTeamPath(targets, tok, teamMemoryRoot, cwd);
			}
		}

		BASH_DEST_CMD_RE.lastIndex = 0;
		while ((match = BASH_DEST_CMD_RE.exec(segment)) !== null) {
			const args = tokenizeSimpleArgs(match[1] || "").filter((tok) => tok && !tok.startsWith("-"));
			const dest = args.length > 0 ? args[args.length - 1] : "";
			addResolvedTeamPath(targets, dest, teamMemoryRoot, cwd);
		}

		BASH_MUTATE_CMD_RE.lastIndex = 0;
		while ((match = BASH_MUTATE_CMD_RE.exec(segment)) !== null) {
			const full = match[0];
			if (/^sed\b/.test(full) && !/\s-i\b|\s--in-place\b/.test(full)) {
				continue;
			}
			for (const tok of tokenizeSimpleArgs(match[1] || "")) {
				if (tok.startsWith("-")) {
					continue;
				}
				addResolvedTeamPath(targets, tok, teamMemoryRoot, cwd);
			}
		}

		if (/\b(?:python\d*|node)\b/.test(segment) && BASH_SCRIPT_WRITE_RE.test(segment)) {
			BASH_QUOTED_PATH_RE.lastIndex = 0;
			while ((match = BASH_QUOTED_PATH_RE.exec(segment)) !== null) {
				addResolvedTeamPath(targets, match[2], teamMemoryRoot, cwd);
			}
		}
	}

	// 3. Interpreter heredocs (`python3 - <<'PY'`, `node <<'JS'`) and multi-line inline scripts.
	const inspectScriptBody = (body) => {
		if (!body.includes("memory/team/") || !BASH_SCRIPT_WRITE_RE.test(body)) {
			return;
		}
		BASH_QUOTED_PATH_RE.lastIndex = 0;
		while ((match = BASH_QUOTED_PATH_RE.exec(body)) !== null) {
			addResolvedTeamPath(targets, match[2], teamMemoryRoot, cwd);
		}
	};
	for (const body of scriptBodies) {
		inspectScriptBody(body);
	}
	BASH_INLINE_SCRIPT_RE.lastIndex = 0;
	let scriptMatch;
	while ((scriptMatch = BASH_INLINE_SCRIPT_RE.exec(stripped)) !== null) {
		inspectScriptBody(scriptMatch[2]);
	}

	return targets;
}

/**
 * Heuristic check for bash commands that likely mutate `memory/team/` directly
 * (as opposed to invoking `mc exec`/`mc submit` or read-only shell commands).
 */
export function isLikelySelfTeamWriteBash(command) {
	if (typeof command !== "string" || !command) {
		return false;
	}
	if (!command.includes("memory/team")) {
		return false;
	}
	const stripped = stripHeredocBodies(command);
	for (const segment of splitShellSegments(stripped)) {
		if (!segment.includes("memory/team")) {
			continue;
		}
		if (BASH_MC_EXEC_RE.test(segment)) {
			continue;
		}
		if (BASH_WRITE_RE.test(segment)) {
			return true;
		}
	}
	return false;
}

function appendTextBlock(content, addition, markerToAvoid = "") {
	if (!addition) {
		return null;
	}
	if (typeof content === "string") {
		if (markerToAvoid && content.includes(markerToAvoid)) {
			return null;
		}
		return content ? `${content}\n\n${addition}` : addition;
	}
	if (Array.isArray(content)) {
		if (
			markerToAvoid &&
			content.some(
				(part) =>
					part &&
					typeof part === "object" &&
					part.type === "text" &&
					typeof part.text === "string" &&
					part.text.includes(markerToAvoid),
			)
		) {
			return null;
		}
		const cloned = content.map((part) => (part && typeof part === "object" ? { ...part } : part));
		for (let i = cloned.length - 1; i >= 0; i -= 1) {
			const part = cloned[i];
			if (part && typeof part === "object" && part.type === "text" && typeof part.text === "string") {
				part.text = part.text ? `${part.text}\n${addition}` : addition;
				return cloned;
			}
		}
		cloned.push({ type: "text", text: addition });
		return cloned;
	}
	return [{ type: "text", text: addition }];
}

function hasSnapshotMarker(text) {
	return text.includes(TEAM_SNAPSHOT_START) || text.includes(PRIVATE_SNAPSHOT_START);
}

function appendSnapshotToUserContent(content, snapshot) {
	if (!snapshot) {
		return null;
	}
	if (typeof content === "string") {
		if (hasSnapshotMarker(content)) {
			return null;
		}
		return content ? `${content}\n\n${snapshot}` : snapshot;
	}
	if (Array.isArray(content)) {
		if (
			content.some(
				(part) =>
					part &&
					typeof part === "object" &&
					part.type === "text" &&
					typeof part.text === "string" &&
					hasSnapshotMarker(part.text),
			)
		) {
			return null;
		}
		const cloned = content.map((part) => (part && typeof part === "object" ? { ...part } : part));
		for (let i = cloned.length - 1; i >= 0; i -= 1) {
			const part = cloned[i];
			if (part && typeof part === "object" && part.type === "text" && typeof part.text === "string") {
				part.text = part.text ? `${part.text}\n\n${snapshot}` : snapshot;
				return cloned;
			}
		}
		cloned.push({ type: "text", text: snapshot });
		return cloned;
	}
	return [{ type: "text", text: snapshot }];
}

function setBoundedCache(map, key, value, maxSize) {
	if (map.has(key)) {
		map.delete(key);
	}
	map.set(key, value);
	while (map.size > maxSize) {
		const oldestKey = map.keys().next().value;
		map.delete(oldestKey);
	}
}

function extractCallMeta(toolName, input, teamMemoryRoot, cwd) {
	const name = typeof toolName === "string" ? toolName : "";
	const args = input && typeof input === "object" ? input : {};
	const teamRelPath =
		name === "read" || name === "write" || name === "edit"
			? resolveTeamRelPath(args.path, teamMemoryRoot, cwd)
			: null;
	const command = name === "bash" && typeof args.command === "string" ? args.command : "";
	const selfBashPaths =
		name === "bash" ? extractSelfTeamWritePathsFromBash(command, teamMemoryRoot, cwd) : new Set();
	const likelySelfBashWildcard =
		name === "bash" &&
		selfBashPaths.size === 0 &&
		!BASH_MC_EXEC_RE.test(command) &&
		isLikelySelfTeamWriteBash(command);
	return { toolName: name, teamRelPath, selfBashPaths, likelySelfBashWildcard };
}

/**
 * Register shared-memory snapshot injection, private-memory index injection,
 * and optional external-change hints on `pi`.
 * Returns `false` without registering any hooks when neither memory root is active.
 */
export function registerTeamMemory(
	pi,
	{
		enabled = false,
		teamMemoryRoot = null,
		privateMemoryRoot = null,
		externalChangeHints = false,
		now = Date.now,
	} = {},
) {
	const hasShared = Boolean(
		enabled && typeof teamMemoryRoot === "string" && teamMemoryRoot.trim(),
	);
	const hasPrivate = Boolean(
		typeof privateMemoryRoot === "string" && privateMemoryRoot.trim(),
	);
	if (!hasShared && !hasPrivate) {
		return false;
	}
	const hintsEnabled = Boolean(hasShared && externalChangeHints);
	const rootDir = hasShared ? teamMemoryRoot.trim() : null;
	const privDir = hasPrivate ? privateMemoryRoot.trim() : null;
	let knownFiles = hasShared ? scanTeamMemoryDir(rootDir) : new Map();
	const snapshotByEpoch = new Map();
	const pendingExternal = new Map();
	const activeToolCalls = new Map();

	const getFrozenEpochSnapshot = (epochKey, { clearOnEmpty = false } = {}) => {
		if (!snapshotByEpoch.has(epochKey)) {
			const nowMs = safeNowMs(now);
			const parts = [];
			if (hasShared) {
				const teamBlock = buildTeamMemorySnapshot(rootDir, { nowMs });
				if (teamBlock) {
					parts.push(teamBlock);
				}
			}
			if (hasPrivate) {
				const privBlock = buildPrivateMemoryIndex(privDir, { nowMs });
				if (privBlock) {
					parts.push(privBlock);
				}
			}
			const block = parts.join("\n\n");
			setBoundedCache(snapshotByEpoch, epochKey, block, MAX_SNAPSHOT_EPOCHS);
			if (hasShared && (block || clearOnEmpty)) {
				knownFiles = scanTeamMemoryDir(rootDir);
				pendingExternal.clear();
			}
		}
		return snapshotByEpoch.get(epochKey) || "";
	};

	const recordExternalDiff = (prev, next, skipFn = null) => {
		for (const change of diffSnapshots(prev, next)) {
			if (skipFn && skipFn(change)) {
				continue;
			}
			pendingExternal.set(change.relPath, change);
		}
	};

	pi.on("session_start", () => {
		knownFiles = hasShared ? scanTeamMemoryDir(rootDir) : new Map();
		snapshotByEpoch.clear();
		pendingExternal.clear();
		activeToolCalls.clear();
		return undefined;
	});

	pi.on("context", (event) => {
		if (!event || !Array.isArray(event.messages) || event.messages.length === 0) {
			return undefined;
		}
		const first = event.messages[0];
		if (!first || typeof first !== "object") {
			return undefined;
		}
		if (first.role === "compactionSummary" && typeof first.summary === "string") {
			const epochKey = `compact:${String(first.fromId || first.timestamp || "0")}`;
			const block = getFrozenEpochSnapshot(epochKey, { clearOnEmpty: true });
			if (!block || hasSnapshotMarker(first.summary)) {
				return undefined;
			}
			return {
				messages: [
					{ ...first, summary: `${first.summary}\n\n${block}` },
					...event.messages.slice(1),
				],
			};
		}
		if (first.role === "user") {
			const epochKey = `initial:${String(first.timestamp || "0")}`;
			const block = getFrozenEpochSnapshot(epochKey, { clearOnEmpty: false });
			if (!block) {
				return undefined;
			}
			const updatedContent = appendSnapshotToUserContent(first.content, block);
			if (updatedContent === null) {
				return undefined;
			}
			return {
				messages: [{ ...first, content: updatedContent }, ...event.messages.slice(1)],
			};
		}
		return undefined;
	});

	if (hintsEnabled) {
		pi.on("tool_call", (event, ctx) => {
			if (!event || typeof event !== "object") {
				return undefined;
			}
			const pre = scanTeamMemoryDir(rootDir);
			recordExternalDiff(knownFiles, pre);
			knownFiles = pre;
			if (event.toolCallId !== undefined) {
				const cwd = ctx && typeof ctx.cwd === "string" ? ctx.cwd : process.cwd();
				setBoundedCache(
					activeToolCalls,
					event.toolCallId,
					extractCallMeta(event.toolName, event.input, rootDir, cwd),
					MAX_ACTIVE_CALLS,
				);
			}
			return undefined;
		});

		pi.on("tool_result", (event, ctx) => {
			if (!event || typeof event !== "object") {
				return undefined;
			}
			const cwd = ctx && typeof ctx.cwd === "string" ? ctx.cwd : process.cwd();
			let meta = null;
			if (event.toolCallId !== undefined && activeToolCalls.has(event.toolCallId)) {
				meta = activeToolCalls.get(event.toolCallId);
				activeToolCalls.delete(event.toolCallId);
			} else {
				meta = extractCallMeta(event.toolName, event.input, rootDir, cwd);
			}
			const post = scanTeamMemoryDir(rootDir);
			const during = diffSnapshots(knownFiles, post);
			knownFiles = post;

			if (meta.toolName === "read" && meta.teamRelPath) {
				pendingExternal.delete(meta.teamRelPath);
			}
			for (const change of during) {
				if (
					(meta.toolName === "write" || meta.toolName === "edit") &&
					meta.teamRelPath === change.relPath
				) {
					continue;
				}
				if (meta.toolName === "bash") {
					if (meta.selfBashPaths && meta.selfBashPaths.has(change.relPath)) {
						continue;
					}
					if (meta.likelySelfBashWildcard) {
						continue;
					}
				}
				pendingExternal.set(change.relPath, change);
			}
			if (pendingExternal.size === 0) {
				return undefined;
			}
			const hint = formatExternalChangeHint([...pendingExternal.values()]);
			pendingExternal.clear();
			if (!hint) {
				return undefined;
			}
			const nextContent = appendTextBlock(event.content, hint);
			if (nextContent === null) {
				return undefined;
			}
			const patch = { content: nextContent };
			if (event.structuredContent !== undefined) {
				patch.structuredContent = event.structuredContent;
			}
			return patch;
		});
	}

	return true;
}
