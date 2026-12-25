import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
	HEAD_KEEP_CHARS,
	HYGIENE_MARKER,
	MAX_MODIFIED_FILES,
	MAX_PREVIOUS_SUMMARY_CHARS,
	MAX_READ_FILES,
	TAIL_KEEP_CHARS,
	TELEMETRY_FILENAME,
	EXEC_TELEMETRY_FILENAME,
	TELEMETRY_MARKER,
	formatRunTelemetryBlock,
	registerCompactionHygiene,
	sanitizeCompactionPreparation,
} from "../pi_runtime/extensions/compaction-hygiene.js";

function assistantToolCalls(calls) {
	return {
		role: "assistant",
		content: calls.map(({ name, path }) => ({
			type: "toolCall",
			name,
			arguments: { path },
		})),
	};
}

test("prunes 500 historical fileOps down to bounded slice + memory paths", () => {
	const read = new Set();
	const written = new Set();
	const edited = new Set();
	for (let i = 0; i < 250; i += 1) {
		read.add(`/workspace/code/old_read_${i}.js`);
		written.add(`/workspace/code/old_write_${i}.js`);
	}
	read.add("/memory/team/world.md");
	edited.add("/workspace/memory/private/notes.md");

	const messagesToSummarize = [
		assistantToolCalls(
			Array.from({ length: 30 }, (_, i) => ({
				name: "read",
				path: `/workspace/code/recent_read_${i}.js`,
			})),
		),
		assistantToolCalls(
			Array.from({ length: 35 }, (_, i) => ({
				name: "write",
				path: `/workspace/code/recent_write_${i}.js`,
			})),
		),
	];
	const turnPrefixMessages = [
		assistantToolCalls([
			{ name: "edit", path: "/workspace/code/prefix_edit.js" },
			{ name: "read", path: "/workspace/code/prefix_read.js" },
		]),
	];

	const prep = {
		fileOps: { read, written, edited },
		messagesToSummarize,
		turnPrefixMessages,
		previousSummary: "",
	};
	const stats = sanitizeCompactionPreparation(prep);

	assert.ok(read.size <= MAX_READ_FILES, `read=${read.size}`);
	assert.ok(written.size + edited.size <= MAX_MODIFIED_FILES, `mod=${written.size + edited.size}`);
	assert.equal(stats.readCount, read.size);
	assert.equal(stats.modifiedCount, written.size + edited.size);
	assert.ok(read.has("/memory/team/world.md"));
	assert.ok(read.has("/workspace/code/prefix_read.js"));
	assert.ok(edited.has("/workspace/memory/private/notes.md"));
	assert.ok(edited.has("/workspace/code/prefix_edit.js"));
	assert.ok(!read.has("/workspace/code/old_read_0.js"));
	assert.ok(!written.has("/workspace/code/old_write_0.js"));
	assert.ok(written.has("/workspace/code/recent_write_34.js"));
});

test("strips file-tag blocks, caps 60KB summary preserving head/tail, and is idempotent", () => {
	const filler = "Old Day 14 micro detail: gaps=0 at (-35,68,-61).\n".repeat(1300);
	const raw = [
		"## Goal\nDefeat the Ender Dragon.",
		"<read-files>\n/workspace/a.js\n/workspace/b.js\n</read-files>",
		"<modified-files>\n/workspace/c.js\n</modified-files>",
		filler,
		"## Next Steps\nRelight portal and gather blaze rods at (-99,63,267).",
	].join("\n\n");
	assert.ok(raw.length > 60000);

	const prep = {
		fileOps: { read: new Set(), written: new Set(), edited: new Set() },
		messagesToSummarize: [{ role: "user", content: "next" }],
		turnPrefixMessages: [],
		previousSummary: raw,
	};
	sanitizeCompactionPreparation(prep);
	const first = prep.previousSummary;

	assert.ok(!first.includes("<read-files>"));
	assert.ok(!first.includes("<modified-files>"));
	assert.ok(first.startsWith("## Goal\nDefeat the Ender Dragon."));
	assert.ok(first.includes("## Next Steps\nRelight portal and gather blaze rods at (-99,63,267)."));
	assert.ok(first.includes(HYGIENE_MARKER));
	assert.equal(first.split(HYGIENE_MARKER).length - 1, 1);
	assert.ok(first.length < MAX_PREVIOUS_SUMMARY_CHARS + 1000);
	assert.ok(HEAD_KEEP_CHARS + TAIL_KEEP_CHARS <= MAX_PREVIOUS_SUMMARY_CHARS);

	// Running a second time must keep the exact same output and single marker.
	sanitizeCompactionPreparation(prep);
	assert.equal(prep.previousSummary, first);
	assert.equal(prep.previousSummary.split(HYGIENE_MARKER).length - 1, 1);
});

test("handles null/empty preparation fields and empty fileOps cleanly", () => {
	assert.deepEqual(sanitizeCompactionPreparation(null), {
		readCount: 0,
		modifiedCount: 0,
		summaryChars: 0,
	});
	const prep = {
		fileOps: { read: new Set(), written: new Set(), edited: new Set() },
		messagesToSummarize: [],
		previousSummary: null,
	};
	assert.deepEqual(sanitizeCompactionPreparation(prep), {
		readCount: 0,
		modifiedCount: 0,
		summaryChars: 0,
	});
});

test("registerCompactionHygiene hooks session_before_compact and returns undefined", () => {
	const handlers = new Map();
	const fakePi = {
		on(name, fn) {
			handlers.set(name, fn);
		},
	};
	registerCompactionHygiene(fakePi);
	assert.ok(handlers.has("session_before_compact"));
	const handler = handlers.get("session_before_compact");
	const prep = {
		fileOps: {
			read: new Set(["/workspace/old.js"]),
			written: new Set(),
			edited: new Set(),
		},
		messagesToSummarize: [{ role: "user", content: "next" }],
		previousSummary: "## Goal\nWin.\n\n<read-files>\n/workspace/old.js\n</read-files>",
	};
	const result = handler({ preparation: prep });
	assert.equal(result, undefined);
	assert.equal(prep.fileOps.read.size, 0);
	assert.ok(!prep.previousSummary.includes("<read-files>"));
	assert.ok(prep.previousSummary.includes(HYGIENE_MARKER));
});

test("split-turn without messagesToSummarize omits hygiene instruction and never eats trailing Turn Context", () => {
	const prior = [
		"## Goal\nDefeat the Ender Dragon.",
		"<read-files>\n/workspace/stale.js\n</read-files>",
		"<!-- compaction-hygiene -->\nKeep the updated summary concise (under ~8,000 characters): old instruction.",
		"---\n\n**Turn Context (split turn):**\n\nKeep exploring portal.",
	].join("\n\n");
	const prep = {
		isSplitTurn: true,
		fileOps: { read: new Set(), written: new Set(), edited: new Set() },
		messagesToSummarize: [],
		turnPrefixMessages: [{ role: "user", content: "long turn" }],
		previousSummary: prior,
	};
	sanitizeCompactionPreparation(prep);
	assert.ok(!prep.previousSummary.includes(HYGIENE_MARKER));
	assert.ok(!prep.previousSummary.includes("<!-- compaction-hygiene -->"));
	assert.ok(!prep.previousSummary.includes("<read-files>"));
	assert.ok(prep.previousSummary.includes("**Turn Context (split turn):**"));
	assert.ok(prep.previousSummary.includes("Keep exploring portal."));

	// Also verify bounded start/end block removal preserves trailing Turn Context.
	const priorBounded = [
		"## Goal\nDefeat the Ender Dragon.",
		`${HYGIENE_MARKER}\nBounded instruction line 1.\nBounded instruction line 2.\n<!-- compaction-hygiene:end -->`,
		"---\n\n**Turn Context (split turn):**\n\nResume staircase.",
	].join("\n\n");
	const prep2 = {
		isSplitTurn: true,
		fileOps: { read: new Set(), written: new Set(), edited: new Set() },
		messagesToSummarize: [],
		turnPrefixMessages: [{ role: "user", content: "long turn 2" }],
		previousSummary: priorBounded,
	};
	sanitizeCompactionPreparation(prep2);
	assert.ok(!prep2.previousSummary.includes(HYGIENE_MARKER));
	assert.ok(!prep2.previousSummary.includes("Bounded instruction line"));
	assert.ok(prep2.previousSummary.includes("**Turn Context (split turn):**"));
	assert.ok(prep2.previousSummary.includes("Resume staircase."));
});

test("real Pi 1.4.0 compaction module honors shouldCompact(112K) and in-place preparation mutation", async () => {
	const { shouldCompact } = await import(
		"../pi_runtime/node_modules/@earendil-works/pi-coding-agent/dist/core/compaction/compaction.js"
	);
	const { computeFileLists, formatFileOperations } = await import(
		"../pi_runtime/node_modules/@earendil-works/pi-coding-agent/dist/core/compaction/utils.js"
	);

	const settings = { enabled: true, reserveTokens: 144000, keepRecentTokens: 16000 };
	assert.equal(shouldCompact(112000, 256000, settings), false);
	assert.equal(shouldCompact(112001, 256000, settings), true);

	const read = new Set(["/memory/team/world.md"]);
	const written = new Set();
	const edited = new Set();
	for (let i = 0; i < 60; i += 1) {
		read.add(`/workspace/old_read_${i}.js`);
		written.add(`/workspace/old_write_${i}.js`);
	}
	const prep = {
		fileOps: { read, written, edited },
		messagesToSummarize: [
			assistantToolCalls([
				{ name: "read", path: "/workspace/recent_read.js" },
				{ name: "edit", path: "/workspace/recent_edit.js" },
			]),
		],
		turnPrefixMessages: [],
		previousSummary: "## Goal\nWin.",
	};
	sanitizeCompactionPreparation(prep);
	const { readFiles, modifiedFiles } = computeFileLists(prep.fileOps);
	const formatted = formatFileOperations(readFiles, modifiedFiles);
	assert.ok(readFiles.length <= MAX_READ_FILES);
	assert.ok(modifiedFiles.length <= MAX_MODIFIED_FILES);
	assert.ok(readFiles.includes("/memory/team/world.md"));
	assert.ok(readFiles.includes("/workspace/recent_read.js"));
	assert.ok(modifiedFiles.includes("/workspace/recent_edit.js"));
	assert.ok(!formatted.includes("old_read_0.js"));
	assert.ok(!formatted.includes("old_write_0.js"));
});

test("hygiene instruction preserves 5 domain-neutral sections without harness or strategy terms", () => {
	const prep = {
		fileOps: { read: new Set(), written: new Set(), edited: new Set() },
		messagesToSummarize: [{ role: "user", content: "continue" }],
		turnPrefixMessages: [],
		previousSummary: "## Goal\nComplete task.",
	};
	sanitizeCompactionPreparation(prep);
	const instruction = prep.previousSummary.split(HYGIENE_MARKER)[1] || "";
	for (const required of [
		"(1) Overall Goal & Phase",
		"(2) Permanent Lessons & Constraints",
		"(3) Reusable Helpers & Shared Files",
		"~/memory/team/",
		"~/memory/private/",
		"(4) Current Blockers / Repeated Failures",
		"(5) Current State, Inventory/Locations & Immediate Next Steps",
	]) {
		assert.ok(instruction.includes(required), `missing: ${required}`);
	}
	const lowered = `${instruction}\n${formatRunTelemetryBlock({ startedAtMs: 0, compactionCount: 3, execCalls: 20, shortExecCalls: 8, execErrors: 2 }, 30 * 60000)}`.toLowerCase();
	for (const forbidden of [
		"artifact", "evidence", "events_read", "history_read", "artifact_read",
		"mc_execute", "mc_submit", "mc_wait", "mc_status", "mc_cancel", "mc_pending",
		"mc_jobs", "mc_job_cancel", "ledger", "epoch", "harness", "supervisor",
		"leftover", "runtime reset", "deterministic evaluator", "context_compacted",
		"runtime_epoch", "world_epoch",
		"minecraft", "ender", "dragon", "blaze", "fortress", "nether", "stronghold",
		"diamond", "shield", "bed", "gold", "piglin", "enderman", "village", "chest",
		"farm", "lava", "portal",
	]) {
		assert.ok(!lowered.includes(forbidden), `forbidden term in instruction: ${forbidden}`);
	}
});

test("compaction #1 with empty/undefined previousSummary injects hygiene + telemetry and is idempotent", () => {
	const telemetryBlock = formatRunTelemetryBlock(
		{ startedAtMs: 1000, compactionCount: 1, execCalls: 0, shortExecCalls: 0, execErrors: 0 },
		1000 + 45 * 60000,
	);
	for (const initial of ["", undefined]) {
		const prep = {
			fileOps: { read: new Set(), written: new Set(), edited: new Set() },
			messagesToSummarize: [{ role: "user", content: "first slice" }],
			turnPrefixMessages: [],
			previousSummary: initial,
		};
		sanitizeCompactionPreparation(prep, { telemetryBlock });
		const first = prep.previousSummary;
		assert.ok(first.startsWith("(No prior summary yet.)"));
		assert.ok(first.includes(TELEMETRY_MARKER));
		assert.ok(first.includes("elapsed 45m | compaction #1 | execs 0"));
		assert.ok(first.includes(HYGIENE_MARKER));
		assert.equal(first.split(HYGIENE_MARKER).length - 1, 1);

		// Re-running with the same input keeps a single telemetry + hygiene block.
		sanitizeCompactionPreparation(prep, { telemetryBlock });
		assert.equal(prep.previousSummary, first);
		assert.equal(prep.previousSummary.split(TELEMETRY_MARKER).length - 1, 1);
		assert.equal(prep.previousSummary.split(HYGIENE_MARKER).length - 1, 1);
	}
});

test("telemetry persists across restarts, counts mc exec durations/errors, and freezes per compaction epoch", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "compaction-telemetry-"));
	try {
		let clock = 1_000_000;
		const makeFakePi = () => {
			const handlers = new Map();
			return {
				on(name, fn) {
					if (!handlers.has(name)) handlers.set(name, []);
					handlers.get(name).push(fn);
				},
				emit(name, payload) {
					let out;
					for (const fn of handlers.get(name) || []) {
						const res = fn(payload);
						if (res !== undefined) out = res;
					}
					return out;
				},
			};
		};

		const pi1 = makeFakePi();
		registerCompactionHygiene(pi1, { stateRoot: dir, now: () => clock });
		pi1.emit("session_start", {});

		// 1. Short exec (<5s), success.
		pi1.emit("tool_call", { toolCallId: "e1", toolName: "bash", input: { command: "mc exec --file a.js" } });
		clock += 2000;
		pi1.emit("tool_result", {
			toolCallId: "e1",
			content: [{ type: "text", text: "ok" }],
			structuredContent: { exit_code: 0, wall_time_seconds: 1.8 },
		});

		// 2. Long exec (>=5s), failed exit_code.
		pi1.emit("tool_call", { toolCallId: "e2", toolName: "bash", input: { command: "mc exec --file b.js" } });
		clock += 12000;
		pi1.emit("tool_result", {
			toolCallId: "e2",
			content: [{ type: "text", text: "Status: failed" }],
			structuredContent: { exit_code: 1, wall_time_seconds: 12.0 },
		});

		// Non-mc bash call must not be counted.
		pi1.emit("tool_call", { toolCallId: "b1", toolName: "bash", input: { command: "ls -la" } });
		pi1.emit("tool_result", { toolCallId: "b1", content: [{ type: "text", text: "files" }] });

		// Compaction #1 before + commit.
		clock = 1_000_000 + 60 * 60000;
		const prep1 = {
			fileOps: { read: new Set(), written: new Set(), edited: new Set() },
			messagesToSummarize: [{ role: "user", content: "slice" }],
			turnPrefixMessages: [],
			previousSummary: undefined,
		};
		pi1.emit("session_before_compact", { preparation: prep1 });
		assert.ok(prep1.previousSummary.includes("elapsed 60m | compaction #1 | execs 2 (short <5s: 1, 50%; errors: 1)"));
		pi1.emit("session_compact", {});

		assert.ok(fs.existsSync(path.join(dir, TELEMETRY_FILENAME)));

		// Second instance simulates restart/resume and must keep startedAtMs + counts.
		clock = 1_000_000 + 120 * 60000;
		const pi2 = makeFakePi();
		registerCompactionHygiene(pi2, { stateRoot: dir, now: () => clock });
		pi2.emit("session_start", {});

		const c1 = { role: "compactionSummary", fromId: "c-1", timestamp: clock, summary: "## Goal\nWin." };
		const ctx1 = pi2.emit("context", { messages: [c1] });
		assert.ok(ctx1.messages[0].summary.includes("elapsed 120m | compaction #1 | execs 2 (short <5s: 1, 50%; errors: 1)"));

		// Advance clock + add an exec mid-epoch: context output for same fromId MUST remain frozen.
		clock += 30 * 60000;
		pi2.emit("tool_call", { toolCallId: "e3", toolName: "bash", input: { command: "mc exec --file c.js" } });
		pi2.emit("tool_result", { toolCallId: "e3", isError: true, content: [{ type: "text", text: "Error: boom" }] });
		const ctx1Repeat = pi2.emit("context", { messages: [c1] });
		assert.equal(ctx1Repeat.messages[0].summary, ctx1.messages[0].summary);

		// Already injected summary is idempotent.
		const already = { ...c1, summary: ctx1.messages[0].summary };
		assert.equal(pi2.emit("context", { messages: [already] }), undefined);

		// New compaction epoch refreshes elapsed & counts.
		pi2.emit("session_compact", {});
		const c2 = { role: "compactionSummary", fromId: "c-2", timestamp: clock, summary: "## Goal\nContinue." };
		const ctx2 = pi2.emit("context", { messages: [c2] });
		assert.ok(ctx2.messages[0].summary.includes("elapsed 150m | compaction #2 | execs 3 (short <5s: 2, 67%; errors: 2)"));
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});

test("formatRunTelemetryBlock renders duration and chat stats cleanly without forbidden terms", () => {
	const block = formatRunTelemetryBlock(
		{
			startedAtMs: 0,
			compactionCount: 4,
			execCalls: 42,
			shortExecCalls: 12,
			execErrors: 2,
			totalDurationMs: 525000,
			recentDurationsMs: [10000, 15000],
			chatExecCalls: 28,
			chatSentCount: 35,
			deathCount: 9,
		},
		90 * 60000,
	);
	assert.ok(block.includes("elapsed 90m | compaction #4 | execs 42 (short <5s: 12, 29%; errors: 2)"));
	assert.ok(block.includes("dur med 12.5s, avg 12.5s"));
	assert.ok(block.includes("chat: 67% of execs (35 msgs)"));
	assert.ok(block.includes("deaths: 9"));
	const lowered = block.toLowerCase();
	for (const forbidden of [
		"artifact", "evidence", "events_read", "history_read", "artifact_read",
		"mc_execute", "mc_submit", "mc_wait", "mc_status", "mc_cancel", "mc_pending",
		"mc_jobs", "mc_job_cancel", "ledger", "epoch", "harness", "supervisor",
		"leftover", "runtime reset", "deterministic evaluator", "context_compacted",
		"runtime_epoch", "world_epoch",
		"minecraft", "ender", "dragon", "blaze", "fortress", "nether", "stronghold",
		"diamond", "shield", "bed", "gold", "piglin", "enderman", "village", "chest",
		"farm", "lava", "portal",
	]) {
		assert.ok(!lowered.includes(forbidden), `forbidden term in telemetry block: ${forbidden}`);
	}
});

test("authoritative exec_telemetry.json overrides wrapper-blind bash counts and freezes per epoch", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "compaction-ext-telemetry-"));
	try {
		let clock = 2_000_000;
		const makeFakePi = () => {
			const handlers = new Map();
			return {
				on(name, fn) {
					if (!handlers.has(name)) handlers.set(name, []);
					handlers.get(name).push(fn);
				},
				emit(name, payload) {
					let out;
					for (const fn of handlers.get(name) || []) {
						const res = fn(payload);
						if (res !== undefined) out = res;
					}
					return out;
				},
			};
		};

		// Simulate wrapper script (`./run.sh`) so local bash hook sees 0 mc exec calls.
		const pi = makeFakePi();
		registerCompactionHygiene(pi, { stateRoot: dir, now: () => clock });
		pi.emit("session_start", {});
		pi.emit("tool_call", { toolCallId: "w1", toolName: "bash", input: { command: "./run.sh body.js" } });
		pi.emit("tool_result", { toolCallId: "w1", content: [{ type: "text", text: "ok" }] });

		fs.writeFileSync(
			path.join(dir, EXEC_TELEMETRY_FILENAME),
			JSON.stringify({
				version: 1,
				execCalls: 42,
				shortExecCalls: 12,
				execErrors: 2,
				totalDurationMs: 525000,
				recentDurationsMs: [10000, 15000],
				chatExecCalls: 28,
				chatSentCount: 35,
				deathCount: 9,
			}) + "\n",
			"utf8",
		);

		clock += 60 * 60000;
		const prep = {
			fileOps: { read: new Set(), written: new Set(), edited: new Set() },
			messagesToSummarize: [{ role: "user", content: "slice" }],
			turnPrefixMessages: [],
			previousSummary: "## Goal\nWin.",
		};
		pi.emit("session_before_compact", { preparation: prep });
		assert.ok(prep.previousSummary.includes("execs 42 (short <5s: 12, 29%; errors: 2)"));
		assert.ok(prep.previousSummary.includes("dur med 12.5s, avg 12.5s"));
		assert.ok(prep.previousSummary.includes("chat: 67% of execs (35 msgs)"));
		assert.ok(prep.previousSummary.includes("deaths: 9"));
		assert.ok(prep.previousSummary.includes("re-evaluable negative assumptions"));
		assert.ok(prep.previousSummary.includes("promote proven helpers into reusable files"));
		assert.ok(prep.previousSummary.includes("chat overhead"));
		assert.ok(!prep.previousSummary.includes("teammates crowd"));
		assert.ok(!prep.previousSummary.includes("independent sub-tasks"));

		pi.emit("session_compact", {});
		const c1 = { role: "compactionSummary", fromId: "ext-1", timestamp: clock, summary: "## Goal\nContinue." };
		const ctx1 = pi.emit("context", { messages: [c1] });
		assert.ok(ctx1.messages[0].summary.includes("execs 42"));

		// Mutate exec_telemetry.json mid-epoch -> context for same epoch stays frozen.
		fs.writeFileSync(
			path.join(dir, EXEC_TELEMETRY_FILENAME),
			JSON.stringify({
				version: 1,
				execCalls: 99,
				shortExecCalls: 20,
				execErrors: 5,
				totalDurationMs: 990000,
				recentDurationsMs: [10000],
				chatExecCalls: 50,
				chatSentCount: 80,
			}) + "\n",
			"utf8",
		);
		const ctx1Repeat = pi.emit("context", { messages: [c1] });
		assert.equal(ctx1Repeat.messages[0].summary, ctx1.messages[0].summary);
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});

test("runStructuredCompaction merges split-turn messages, strips thinking, tags compaction purpose, and falls back cleanly", async () => {
	const { runStructuredCompaction, buildStructuredCompactionPrompt } = await import(
		"../pi_runtime/extensions/compaction-hygiene.js"
	);
	const prompt = buildStructuredCompactionPrompt("user: hello", "## (1) Overall Goal & Phase\nDone.", "<!-- run-telemetry:start -->\n[Session clock: elapsed 10m]\n<!-- run-telemetry:end -->");
	for (const heading of [
		"## (1) Overall Goal & Phase",
		"## (2) Permanent Lessons & Constraints",
		"## (3) Reusable Helpers & Shared Files",
		"## (4) Current Blockers / Repeated Failures",
		"## (5) Current State & Immediate Next Steps",
	]) {
		assert.ok(prompt.includes(heading), `missing ${heading}`);
	}
	for (const forbidden of ["minecraft", "mineflayer", "ender dragon", "nether", "stronghold", "blaze", "harness"]) {
		assert.ok(!prompt.toLowerCase().includes(forbidden), `unexpected term ${forbidden}`);
	}

	let capturedModel = null;
	let capturedPurpose = null;
	let capturedPrompt = "";
	const fakeFetch = async (_url, init) => {
		capturedPurpose = new Headers(init.headers).get("x-mc-request-purpose");
		return new Response("ok");
	};
	const fakeStream = async (model, ctx, opts) => {
		capturedModel = model;
		const userMsg = ctx.messages.find((m) => m.role === "user");
		capturedPrompt = userMsg.content[0].text;
		await opts.fetch("http://mcproxy.invalid/v1/chat/completions", { headers: {} });
		return {
			result: async () => ({
				stopReason: "stop",
				content: [{ type: "text", text: "## (1) Overall Goal & Phase\nContinue task." }],
				usage: { input: 100, output: 20, totalTokens: 120 },
			}),
		};
	};
	const prep = {
		isSplitTurn: true,
		firstKeptEntryId: "entry-keep-1",
		tokensBefore: 170500,
		messagesToSummarize: [],
		turnPrefixMessages: [{ role: "user", content: "split turn content" }],
		previousSummary: "",
		fileOps: { read: new Set(["/memory/team/PINNED.md"]), written: new Set(), edited: new Set() },
	};
	const result = await runStructuredCompaction({
		preparation: prep,
		model: {
			id: "deepseek-v4.1-flash-1214",
			reasoning: true,
			samplingParams: { thinking: { type: "enabled" }, reasoning_effort: "high" },
		},
		apiKey: "tok",
		fetchFn: fakeFetch,
		telemetryBlock: "<!-- run-telemetry:start -->\n[Session clock: elapsed 15m | deaths: 3]\n<!-- run-telemetry:end -->",
		streamSimple: fakeStream,
		convertToLlmFn: (msgs) => msgs,
		serializeConversationFn: (msgs) => msgs.map((m) => m.content).join("\n"),
	});
	assert.ok(result);
	assert.equal(capturedPurpose, "compaction");
	assert.equal(capturedModel.reasoning, true);
	assert.deepEqual(capturedModel.samplingParams.thinking, { type: "enabled" });
	assert.equal(capturedModel.samplingParams.reasoning_effort, "low");
	assert.ok(capturedPrompt.includes("split turn content"));
	assert.ok(!capturedPrompt.includes("No prior history."));
	assert.ok(result.summary.includes("deaths: 3"));
	assert.ok(result.summary.includes("<read-files>\n/memory/team/PINNED.md\n</read-files>"));
	assert.equal(result.firstKeptEntryId, "entry-keep-1");

	// Non-reasoning models or explicit effort="off" stay non-reasoning.
	const { buildCompactionModel } = await import("../pi_runtime/extensions/compaction-hygiene.js");
	const nonReas = buildCompactionModel({ id: "m", reasoning: false, samplingParams: { thinking: { type: "enabled" }, reasoning_effort: "high" } });
	assert.equal(nonReas.reasoning, false);
	assert.deepEqual(nonReas.samplingParams.thinking, { type: "disabled" });
	assert.equal(nonReas.samplingParams.reasoning_effort, undefined);
	const forcedOff = buildCompactionModel(
		{ id: "m", reasoning: true, samplingParams: { thinking: { type: "enabled" }, reasoning_effort: "high" } },
		{ compactionReasoningEffort: "off" },
	);
	assert.equal(forcedOff.reasoning, false);
	assert.deepEqual(forcedOff.samplingParams.thinking, { type: "disabled" });
	assert.equal(forcedOff.samplingParams.reasoning_effort, undefined);

	// Failure returns undefined so caller can fall back to Pi native compaction.
	const failed = await runStructuredCompaction({
		preparation: prep,
		model: { id: "m", reasoning: false },
		apiKey: "tok",
		streamSimple: async () => ({ result: async () => ({ stopReason: "error", content: [] }) }),
		convertToLlmFn: (msgs) => msgs,
		serializeConversationFn: () => "x",
	});
	assert.equal(failed, undefined);
});

test("runStructuredCompaction normalizes context with real pi-ai normalizeContext into a system message", async () => {
	const { runStructuredCompaction, COMPACTION_SYSTEM_PROMPT } = await import(
		"../pi_runtime/extensions/compaction-hygiene.js"
	);
	const { normalizeContext } = await import(
		"../pi_runtime/node_modules/@earendil-works/pi-ai/dist/compat.js"
	);
	let capturedContext = null;
	const prep = {
		isSplitTurn: false,
		firstKeptEntryId: "entry-keep-2",
		tokensBefore: 171000,
		messagesToSummarize: [{ role: "user", content: "earlier turn" }],
		turnPrefixMessages: [],
		previousSummary: "",
		fileOps: { read: new Set(), written: new Set(), edited: new Set() },
	};
	const result = await runStructuredCompaction({
		preparation: prep,
		model: { id: "m", reasoning: false },
		apiKey: "tok",
		normalizeContextFn: normalizeContext,
		streamSimple: async (_model, ctx) => {
			capturedContext = ctx;
			return {
				result: async () => ({
					stopReason: "stop",
					content: [{ type: "text", text: "## (1) Overall Goal & Phase\nDone." }],
					usage: { input: 10, output: 5, totalTokens: 15 },
				}),
			};
		},
		convertToLlmFn: (msgs) => msgs,
		serializeConversationFn: (msgs) => msgs.map((m) => m.content).join("\n"),
	});
	assert.ok(result);
	assert.ok(capturedContext && Array.isArray(capturedContext.messages));
	assert.equal(capturedContext.messages[0].role, "system");
	assert.equal(capturedContext.messages[0].content, COMPACTION_SYSTEM_PROMPT);
	assert.equal(capturedContext.messages[1].role, "user");
	assert.ok(capturedContext.messages[1].content[0].text.includes("earlier turn"));
});

test("execTimeouts omitted when zero, tracked from Status: timed_out, and synced from exec_telemetry.json", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "compaction-ext-timeouts-"));
	try {
		const blockZero = formatRunTelemetryBlock(
			{ startedAtMs: 0, compactionCount: 2, execCalls: 10, shortExecCalls: 1, execErrors: 1, execTimeouts: 0 },
			10 * 60000,
		);
		assert.ok(!blockZero.includes("timeouts:"));
		const blockPos = formatRunTelemetryBlock(
			{ startedAtMs: 0, compactionCount: 2, execCalls: 10, shortExecCalls: 1, execErrors: 3, execTimeouts: 2 },
			10 * 60000,
		);
		assert.ok(blockPos.includes("errors: 3; timeouts: 2"));
		for (const forbidden of [
			"artifact", "evidence", "events_read", "history_read", "artifact_read",
			"mc_execute", "mc_submit", "mc_wait", "mc_status", "mc_cancel", "mc_pending",
			"mc_jobs", "mc_job_cancel", "ledger", "epoch", "harness", "supervisor",
			"leftover", "runtime reset", "deterministic evaluator", "context_compacted",
			"runtime_epoch", "world_epoch",
			"minecraft", "ender", "dragon", "blaze", "fortress", "nether", "stronghold",
			"diamond", "shield", "bed", "gold", "piglin", "enderman", "village", "chest",
			"farm", "lava", "portal",
		]) {
			assert.ok(!blockPos.toLowerCase().includes(forbidden), `forbidden term in timeout block: ${forbidden}`);
		}

		const handlers = new Map();
		const pi = {
			on(name, fn) {
				if (!handlers.has(name)) handlers.set(name, []);
				handlers.get(name).push(fn);
			},
			emit(name, payload) {
				let out;
				for (const fn of handlers.get(name) || []) {
					const res = fn(payload);
					if (res !== undefined) out = res;
				}
				return out;
			},
		};
		registerCompactionHygiene(pi, { stateRoot: dir, now: () => 5000 });
		pi.emit("session_start", {});
		pi.emit("tool_call", { toolCallId: "t1", toolName: "bash", input: { command: "mc exec --file a.js" } });
		pi.emit("tool_result", { toolCallId: "t1", content: [{ type: "text", text: "Error: timeout\nStatus: timed_out" }] });
		const prep1 = {
			fileOps: { read: new Set(), written: new Set(), edited: new Set() },
			messagesToSummarize: [{ role: "user", content: "slice" }],
			turnPrefixMessages: [],
			previousSummary: "## Goal\nWin.",
		};
		pi.emit("session_before_compact", { preparation: prep1 });
		assert.ok(prep1.previousSummary.includes("errors: 1; timeouts: 1"));
		assert.ok(prep1.previousSummary.includes("drop any stale self-imposed limit"));

		fs.writeFileSync(
			path.join(dir, EXEC_TELEMETRY_FILENAME),
			JSON.stringify({
				version: 1,
				execCalls: 20,
				shortExecCalls: 2,
				execErrors: 5,
				execTimeouts: 4,
				totalDurationMs: 200000,
				recentDurationsMs: [10000],
				chatExecCalls: 0,
				chatSentCount: 0,
				deathCount: 0,
			}) + "\n",
			"utf8",
		);
		const prep2 = {
			fileOps: { read: new Set(), written: new Set(), edited: new Set() },
			messagesToSummarize: [{ role: "user", content: "slice" }],
			turnPrefixMessages: [],
			previousSummary: "## Goal\nWin.",
		};
		pi.emit("session_before_compact", { preparation: prep2 });
		assert.ok(prep2.previousSummary.includes("errors: 5; timeouts: 4"));
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});

test("pruneStaleThinkingMessages strips pre-compaction and block-aligned thinking without mutating inputs", async () => {
	const {
		pruneStaleThinkingMessages,
		KEEP_RECENT_REASONING_TURNS,
		REASONING_PRUNE_STRIDE,
	} = await import("../pi_runtime/extensions/compaction-hygiene.js");

	const makeAsst = (ts, idx, { pureThinking = false } = {}) => ({
		role: "assistant",
		timestamp: ts,
		content: pureThinking
			? [{ type: "thinking", thinking: `only-think-${idx}` }]
			: [
				{ type: "thinking", thinking: `think-${idx}` },
				{ type: "toolCall", id: `c${idx}`, name: "bash", arguments: { command: `echo ${idx}` } },
			],
	});
	const makeTool = (ts, idx) => ({
		role: "toolResult",
		timestamp: ts,
		toolCallId: `c${idx}`,
		content: [{ type: "text", text: `out-${idx}` }],
	});
	const hasThinking = (msg) => Array.isArray(msg.content) && msg.content.some((b) => b.type === "thinking");

	// 1. Pre-compaction keepRecent messages (ts <= summary.timestamp) are stripped immediately,
	//    while pure-thinking assistant messages are preserved safely.
	const compactMsg = { role: "compactionSummary", fromId: "c1", timestamp: 1000, summary: "sum" };
	const pre1 = makeAsst(900, 1);
	const prePure = makeAsst(950, 2, { pureThinking: true });
	const post1 = makeAsst(1100, 3);
	const msgsPre = [compactMsg, pre1, makeTool(901, 1), prePure, post1, makeTool(1101, 3)];
	const snapPre = JSON.stringify(msgsPre);
	const resPre = pruneStaleThinkingMessages(msgsPre, { stride: 20, keepRecent: 4 });
	assert.equal(resPre.prunedCount, 1);
	assert.equal(hasThinking(resPre.messages[1]), false);
	assert.equal(resPre.messages[1].content[0].type, "toolCall");
	assert.equal(hasThinking(resPre.messages[3]), true, "pure-thinking message must not be emptied");
	assert.equal(hasThinking(resPre.messages[4]), true);
	assert.equal(JSON.stringify(msgsPre), snapPre, "input messages must never be mutated");

	// 2. Default stride=0 preserves mid-epoch KV cache (no retroactive pruning),
	//    while explicit stride=20 still supports block-aligned pruning if opted in.
	assert.equal(REASONING_PRUNE_STRIDE, 0);
	assert.equal(KEEP_RECENT_REASONING_TURNS, 4);
	const buildEpoch = (count) => {
		const arr = [compactMsg];
		for (let i = 0; i < count; i += 1) {
			arr.push(makeAsst(2000 + i * 2, i));
			arr.push(makeTool(2001 + i * 2, i));
		}
		return arr;
	};
	assert.equal(pruneStaleThinkingMessages(buildEpoch(44)).prunedCount, 0);

	const r23 = pruneStaleThinkingMessages(buildEpoch(23), { stride: 20, keepRecent: 4 });
	assert.equal(r23.prunedCount, 0);

	const r24 = pruneStaleThinkingMessages(buildEpoch(24), { stride: 20, keepRecent: 4 });
	assert.equal(r24.prunedCount, 20);
	const r43 = pruneStaleThinkingMessages(buildEpoch(43), { stride: 20, keepRecent: 4 });
	assert.equal(r43.prunedCount, 20);
	assert.deepEqual(r43.messages.slice(0, 41), r24.messages.slice(0, 41));

	const r44 = pruneStaleThinkingMessages(buildEpoch(44), { stride: 20, keepRecent: 4 });
	assert.equal(r44.prunedCount, 40);

	// 3. Context hook prunes even when telemetry marker is already present.
	const handlers = new Map();
	const pi = {
		on(name, fn) {
			if (!handlers.has(name)) handlers.set(name, []);
			handlers.get(name).push(fn);
		},
		emit(name, payload) {
			let out;
			for (const fn of handlers.get(name) || []) {
				const res = fn(payload);
				if (res !== undefined) out = res;
			}
			return out;
		},
	};
	registerCompactionHygiene(pi, { now: () => 5000 });
	const markedCompact = {
		role: "compactionSummary",
		fromId: "c2",
		timestamp: 1000,
		summary: "## Goal\n<!-- run-telemetry:start -->\n[Session clock: elapsed 1m]\n<!-- run-telemetry:end -->",
	};
	const out = pi.emit("context", { messages: [markedCompact, makeAsst(900, 1), makeTool(901, 1)] });
	assert.ok(out && Array.isArray(out.messages));
	assert.equal(hasThinking(out.messages[1]), false);
});

test("runStructuredCompaction preserves middle sections (2) and (3) when bounding >14K previousSummary", async () => {
	const { runStructuredCompaction } = await import("../pi_runtime/extensions/compaction-hygiene.js");
	const bigPrev = [
		"## (1) Overall Goal & Phase\n" + "goal ".repeat(1200),
		"## (2) Permanent Lessons & Constraints\n- KEEP_LESSON_MARKER\n" + "lesson ".repeat(1200),
		"## (3) Reusable Helpers & Shared Files\n- ~/memory/team/lib.js KEEP_HELPER_MARKER\n" + "helper ".repeat(1200),
		"## (4) Current Blockers / Repeated Failures\n" + "blocker ".repeat(1200),
		"## (5) Current State & Immediate Next Steps\n" + "next ".repeat(1200),
	].join("\n\n");
	let capturedPrompt = "";
	const res = await runStructuredCompaction({
		preparation: {
			firstKeptEntryId: "e1",
			tokensBefore: 170000,
			previousSummary: bigPrev,
			messagesToSummarize: [{ role: "user", content: [{ type: "text", text: "hi" }] }],
			turnPrefixMessages: [],
			fileOps: { read: new Set(), written: new Set(), edited: new Set() },
		},
		model: { id: "test", provider: "mcproxy", contextWindow: 256000, maxTokens: 65536 },
		apiKey: "k",
		convertToLlmFn: (m) => m,
		serializeConversationFn: () => "conv",
		normalizeContextFn: (c) => c,
		streamSimple: async (_m, ctx) => {
			capturedPrompt = ctx.messages[0].content[0].text;
			return {
				result: async () => ({
					stopReason: "stop",
					content: [{ type: "text", text: "## (1) Overall Goal & Phase\nOK" }],
					usage: {},
				}),
			};
		},
	});
	assert.ok(res);
	assert.ok(capturedPrompt.includes("KEEP_LESSON_MARKER"), "Section (2) must not be sliced away");
	assert.ok(capturedPrompt.includes("KEEP_HELPER_MARKER"), "Section (3) must not be sliced away");
});
