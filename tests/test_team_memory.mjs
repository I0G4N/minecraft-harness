import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
	FRAGMENTED_NO_PINNED_THRESHOLD,
	MAX_CODE_INDEX_FILES,
	MAX_INDEX_FILES,
	MAX_PINNED_CHARS,
	MAX_PRIVATE_INDEX_FILES,
	PINNED_FILENAME,
	PRIVATE_SNAPSHOT_END,
	PRIVATE_SNAPSHOT_START,
	TEAM_SNAPSHOT_END,
	TEAM_SNAPSHOT_START,
	buildPrivateMemoryIndex,
	buildTeamMemorySnapshot,
	diffSnapshots,
	extractSelfTeamWritePathsFromBash,
	formatExternalChangeHint,
	isLikelySelfTeamWriteBash,
	registerTeamMemory,
	resolveTeamRelPath,
	scanTeamMemoryDir,
} from "../pi_runtime/extensions/team-memory.js";

function withTempDir(fn) {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "team-mem-test-"));
	try {
		return fn(dir);
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
}

function createFakePi() {
	const handlers = new Map();
	return {
		handlers,
		on(event, fn) {
			if (!handlers.has(event)) {
				handlers.set(event, []);
			}
			handlers.get(event).push(fn);
		},
		emit(event, payload, ctx = { cwd: process.cwd() }) {
			let result;
			for (const fn of handlers.get(event) || []) {
				const out = fn(payload, ctx);
				if (out !== undefined) {
					result = out;
				}
			}
			return result;
		},
	};
}

test("buildTeamMemorySnapshot handles empty dir, ordering, hidden/tmp skips, and 6000-char cap", () => {
	withTempDir((root) => {
		assert.equal(buildTeamMemorySnapshot(root), "");

		fs.writeFileSync(path.join(root, ".hidden.md"), "ignore");
		fs.writeFileSync(path.join(root, "draft.md.tmp"), "ignore");
		fs.writeFileSync(path.join(root, "notes.swp"), "ignore");
		fs.writeFileSync(path.join(root, "backup~"), "ignore");
		fs.writeFileSync(path.join(root, "world.md"), "status ok");
		fs.mkdirSync(path.join(root, "helpers"), { recursive: true });
		fs.writeFileSync(path.join(root, "helpers", "util.js"), "export const x = 1;");
		// Symlink inside shared dir must be skipped by scanTeamMemoryDir.
		fs.symlinkSync(path.join(root, "world.md"), path.join(root, "link.md"));

		const longPinned = `${"A".repeat(MAX_PINNED_CHARS + 500)}\0tail`;
		fs.writeFileSync(path.join(root, PINNED_FILENAME), longPinned, "utf8");

		const scanned = scanTeamMemoryDir(root);
		assert.ok(scanned.has("PINNED.md"));
		assert.ok(scanned.has("world.md"));
		assert.ok(scanned.has("helpers/util.js"));
		assert.ok(!scanned.has(".hidden.md"));
		assert.ok(!scanned.has("draft.md.tmp"));
		assert.ok(!scanned.has("notes.swp"));
		assert.ok(!scanned.has("backup~"));
		assert.ok(!scanned.has("link.md"));

		const snap = buildTeamMemorySnapshot(root);
		assert.ok(snap.startsWith(TEAM_SNAPSHOT_START));
		assert.ok(snap.endsWith(TEAM_SNAPSHOT_END));
		const pinnedIdx = snap.indexOf("- ~/memory/team/PINNED.md");
		const worldIdx = snap.indexOf("- ~/memory/team/world.md");
		assert.ok(pinnedIdx !== -1 && worldIdx !== -1 && pinnedIdx < worldIdx);
		assert.ok(!snap.includes("\0"));
		assert.ok(snap.includes("truncated at 6000 chars"));

		// Verify index capping with > MAX_INDEX_FILES files.
		for (let i = 0; i < MAX_INDEX_FILES + 5; i += 1) {
			fs.writeFileSync(path.join(root, `topic_${i}.md`), "x");
		}
		const capped = buildTeamMemorySnapshot(root);
		assert.ok(capped.includes("more)"));
	});
});

test("context hook freezes snapshot per epoch and refreshes after new compaction epoch", () => {
	withTempDir((root) => {
		const pinnedPath = path.join(root, PINNED_FILENAME);
		fs.writeFileSync(pinnedPath, "Lesson v1: verify outputs.", "utf8");
		const pi = createFakePi();
		assert.equal(registerTeamMemory(pi, { enabled: true, teamMemoryRoot: root }), true);

		const initialMsg = {
			role: "user",
			timestamp: 1001,
			content: [{ type: "text", text: "Begin task." }],
		};
		const r1 = pi.emit("context", { type: "context", messages: [initialMsg] });
		assert.ok(r1 && r1.messages);
		const snap1 = r1.messages[0].content[0].text;
		assert.ok(snap1.includes("Lesson v1: verify outputs."));

		// Modify disk mid-epoch: same initial epoch MUST stay byte-for-byte identical.
		fs.writeFileSync(pinnedPath, "Lesson v2: updated rule.", "utf8");
		fs.writeFileSync(path.join(root, "extra.md"), "new file");
		const r2 = pi.emit("context", { type: "context", messages: [initialMsg] });
		assert.equal(r2.messages[0].content[0].text, snap1);

		// Compaction epoch 1 sees v2 + extra.md.
		const compact1 = {
			role: "compactionSummary",
			fromId: "entry-1",
			timestamp: 2001,
			summary: "## Goal\nFinish task.",
		};
		const c1 = pi.emit("context", { type: "context", messages: [compact1] });
		assert.ok(c1.messages[0].summary.includes("Lesson v2: updated rule."));
		assert.ok(c1.messages[0].summary.includes("extra.md"));

		// Mutate again during compact1: MUST remain frozen.
		fs.writeFileSync(pinnedPath, "Lesson v3: post-compaction.", "utf8");
		const c1Repeat = pi.emit("context", { type: "context", messages: [compact1] });
		assert.equal(c1Repeat.messages[0].summary, c1.messages[0].summary);

		// New compaction epoch (different fromId) refreshes to v3.
		const compact2 = {
			role: "compactionSummary",
			fromId: "entry-2",
			timestamp: 3001,
			summary: "## Goal\nContinue task.",
		};
		const c2 = pi.emit("context", { type: "context", messages: [compact2] });
		assert.ok(c2.messages[0].summary.includes("Lesson v3: post-compaction."));
		assert.ok(!c2.messages[0].summary.includes("Lesson v2: updated rule."));

		// Idempotent if marker is already present.
		const already = {
			role: "compactionSummary",
			fromId: "entry-2",
			timestamp: 3001,
			summary: c2.messages[0].summary,
		};
		assert.equal(pi.emit("context", { type: "context", messages: [already] }), undefined);
	});
});

test("tool_call/tool_result notify once on external updates, suppress self-writes, clear on read, preserve structuredContent", () => {
	withTempDir((root) => {
		const fakeHome = path.join(root, "home");
		const teamDir = path.join(root, "team");
		const wsDir = path.join(root, "workspace");
		fs.mkdirSync(path.join(fakeHome, "memory"), { recursive: true });
		fs.mkdirSync(teamDir, { recursive: true });
		fs.mkdirSync(path.join(wsDir, "memory"), { recursive: true });
		fs.symlinkSync(teamDir, path.join(fakeHome, "memory", "team"));
		fs.symlinkSync(teamDir, path.join(wsDir, "memory", "team"));

		const prevHome = process.env.HOME;
		process.env.HOME = fakeHome;
		try {
			assert.equal(resolveTeamRelPath("~/memory/team/a.md", teamDir, wsDir), "a.md");
			assert.equal(resolveTeamRelPath("memory/team/sub/b.md", teamDir, wsDir), "sub/b.md");
			assert.equal(resolveTeamRelPath(path.join(wsDir, "private.md"), teamDir, wsDir), null);
			assert.equal(isLikelySelfTeamWriteBash("echo hi > ~/memory/team/a.md"), true);
			assert.equal(isLikelySelfTeamWriteBash("cat ~/memory/team/a.md"), false);
			assert.equal(isLikelySelfTeamWriteBash("mc exec --file run.js # memory/team"), false);

			const pi = createFakePi();
			assert.equal(registerTeamMemory(pi, { enabled: true, teamMemoryRoot: teamDir, externalChangeHints: true }), true);

			// 1. Self-write via write tool -> suppressed.
			const selfWritePath = path.join(teamDir, "self.md");
			pi.emit("tool_call", { toolCallId: "t1", toolName: "write", input: { path: "~/memory/team/self.md" } }, { cwd: wsDir });
			fs.writeFileSync(selfWritePath, "my note");
			const r1 = pi.emit("tool_result", {
				toolCallId: "t1",
				toolName: "write",
				input: { path: "~/memory/team/self.md" },
				content: [{ type: "text", text: "wrote file" }],
			}, { cwd: wsDir });
			assert.equal(r1, undefined);

			// 2. Self-write via bash redirection -> suppressed.
			pi.emit("tool_call", { toolCallId: "t2", toolName: "bash", input: { command: "echo ok > memory/team/bash_self.md" } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "bash_self.md"), "ok");
			const r2 = pi.emit("tool_result", {
				toolCallId: "t2",
				toolName: "bash",
				input: { command: "echo ok > memory/team/bash_self.md" },
				content: [{ type: "text", text: "" }],
				structuredContent: { output: "", truncated: false, exit_code: 0, wall_time_seconds: 0.1 },
			}, { cwd: wsDir });
			assert.equal(r2, undefined);

			// 3. External update BEFORE tool_call -> reported once, structuredContent preserved!
			fs.writeFileSync(path.join(teamDir, "peer.md"), "shared helper pointer");
			const structured = { output: "ok", truncated: false, exit_code: 0, wall_time_seconds: 0.2 };
			pi.emit("tool_call", { toolCallId: "t3", toolName: "bash", input: { command: "echo ok" } }, { cwd: wsDir });
			const r3 = pi.emit("tool_result", {
				toolCallId: "t3",
				toolName: "bash",
				input: { command: "echo ok" },
				content: [{ type: "text", text: "ok" }],
				structuredContent: structured,
			}, { cwd: wsDir });
			assert.ok(r3);
			assert.deepEqual(r3.structuredContent, structured);
			assert.ok(r3.content[0].text.includes("[Note: shared memory updated by teammate: peer.md"));
			assert.ok(!r3.content[0].text.includes("read ~/memory/team/ to sync"));

			// 4. Next tool result without new external edits -> no repeat hint.
			pi.emit("tool_call", { toolCallId: "t4", toolName: "bash", input: { command: "echo again" } }, { cwd: wsDir });
			assert.equal(
				pi.emit("tool_result", {
					toolCallId: "t4",
					toolName: "bash",
					input: { command: "echo again" },
					content: [{ type: "text", text: "again" }],
				}, { cwd: wsDir }),
				undefined,
			);

			// 5. External update before a read of that exact file -> cleared, no redundant hint.
			fs.writeFileSync(path.join(teamDir, "peer.md"), "shared helper pointer v2\n");
			pi.emit("tool_call", { toolCallId: "t5", toolName: "read", input: { path: "~/memory/team/peer.md" } }, { cwd: wsDir });
			assert.equal(
				pi.emit("tool_result", {
					toolCallId: "t5",
					toolName: "read",
					input: { path: "~/memory/team/peer.md" },
					content: [{ type: "text", text: "shared helper pointer v2\n" }],
				}, { cwd: wsDir }),
				undefined,
			);

			// 6. External update DURING a bash command -> reported and cleared.
			pi.emit("tool_call", { toolCallId: "t6", toolName: "bash", input: { command: "echo running" } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "helper.js"), "export function helper() {}\n");
			const r6 = pi.emit("tool_result", {
				toolCallId: "t6",
				toolName: "bash",
				input: { command: "echo running" },
				content: [{ type: "text", text: "running" }],
			}, { cwd: wsDir });
			assert.ok(r6);
			assert.ok(r6.content[0].text.includes("helper.js"));

			// 7. Chained heredoc write + mc exec suppresses ONLY the self-written file.
			const chainedHeredoc = "cat > ~/memory/team/player1.md <<'EOF'\nhi\nEOF\nmc exec --file run.js";
			assert.deepEqual([...extractSelfTeamWritePathsFromBash(chainedHeredoc, teamDir, wsDir)], ["player1.md"]);
			pi.emit("tool_call", { toolCallId: "t7", toolName: "bash", input: { command: chainedHeredoc } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "player1.md"), "hi\n");
			assert.equal(
				pi.emit("tool_result", {
					toolCallId: "t7",
					toolName: "bash",
					input: { command: chainedHeredoc },
					content: [{ type: "text", text: "ok" }],
				}, { cwd: wsDir }),
				undefined,
			);

			// 8. Chained heredoc write + teammate update to another file STILL notifies the teammate file.
			pi.emit("tool_call", { toolCallId: "t8", toolName: "bash", input: { command: chainedHeredoc } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "player1.md"), "hi v2\n");
			fs.writeFileSync(path.join(teamDir, "p2lib.js"), "export const v = 2;\n");
			const r8 = pi.emit("tool_result", {
				toolCallId: "t8",
				toolName: "bash",
				input: { command: chainedHeredoc },
				content: [{ type: "text", text: "ok" }],
			}, { cwd: wsDir });
			assert.ok(r8);
			assert.ok(r8.content[0].text.includes("[Note: shared memory updated by teammate: p2lib.js"));
			assert.ok(!r8.content[0].text.includes("player1.md"));

			// 9. Chained mv and tee + mc exec suppress their explicit targets.
			const mvCmd = "mv /tmp/s.tmp ~/memory/team/status.md && mc exec --file run.js";
			assert.deepEqual([...extractSelfTeamWritePathsFromBash(mvCmd, teamDir, wsDir)], ["status.md"]);
			pi.emit("tool_call", { toolCallId: "t9", toolName: "bash", input: { command: mvCmd } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "status.md"), "moved\n");
			assert.equal(
				pi.emit("tool_result", {
					toolCallId: "t9",
					toolName: "bash",
					input: { command: mvCmd },
					content: [{ type: "text", text: "ok" }],
				}, { cwd: wsDir }),
				undefined,
			);

			const teeCmd = "printf hi | tee -a ~/memory/team/notes.md && mc exec --file run.js";
			assert.deepEqual([...extractSelfTeamWritePathsFromBash(teeCmd, teamDir, wsDir)], ["notes.md"]);
			pi.emit("tool_call", { toolCallId: "t10", toolName: "bash", input: { command: teeCmd } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "notes.md"), "hi\n");
			assert.equal(
				pi.emit("tool_result", {
					toolCallId: "t10",
					toolName: "bash",
					input: { command: teeCmd },
					content: [{ type: "text", text: "ok" }],
				}, { cwd: wsDir }),
				undefined,
			);

			// 10. Read-only mc exec of a team helper while teammate edits it STILL notifies.
			const runHelperCmd = "mc exec --file ~/memory/team/helper.js";
			assert.deepEqual([...extractSelfTeamWritePathsFromBash(runHelperCmd, teamDir, wsDir)], []);
			pi.emit("tool_call", { toolCallId: "t11", toolName: "bash", input: { command: runHelperCmd } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "helper.js"), "export function helper() { return 2; }\n");
			const r11 = pi.emit("tool_result", {
				toolCallId: "t11",
				toolName: "bash",
				input: { command: runHelperCmd },
				content: [{ type: "text", text: "ok" }],
			}, { cwd: wsDir });
			assert.ok(r11);
			assert.ok(r11.content[0].text.includes("helper.js"));
		} finally {
			if (prevHome === undefined) {
				delete process.env.HOME;
			} else {
				process.env.HOME = prevHome;
			}
		}
	});
});

test("registerTeamMemory is passive by default (snapshot only, zero mid-turn hints)", () => {
	withTempDir((root) => {
		const pinnedPath = path.join(root, PINNED_FILENAME);
		fs.writeFileSync(pinnedPath, "Shared baseline.\n", "utf8");
		fs.writeFileSync(path.join(root, "lib.js"), "export const v = 1;\n", "utf8");
		const pi = createFakePi();
		assert.equal(registerTeamMemory(pi, { enabled: true, teamMemoryRoot: root }), true);
		assert.ok(pi.handlers.has("session_start"));
		assert.ok(pi.handlers.has("context"));
		assert.ok(!pi.handlers.has("tool_call"));
		assert.ok(!pi.handlers.has("tool_result"));

		const initialMsg = { role: "user", timestamp: 1, content: [{ type: "text", text: "Start." }] };
		const ctxOut = pi.emit("context", { type: "context", messages: [initialMsg] });
		assert.ok(ctxOut.messages[0].content[0].text.includes("Shared baseline."));
		assert.ok(ctxOut.messages[0].content[0].text.includes("Shared code modules under ~/memory/team/"));

		fs.writeFileSync(path.join(root, "peer.md"), "update\n", "utf8");
		assert.equal(
			pi.emit("tool_result", { toolCallId: "x1", toolName: "bash", input: { command: "echo hi" }, content: [{ type: "text", text: "hi" }] }),
			undefined,
		);
	});
});

test("registerTeamMemory is a no-op when disabled", () => {
	withTempDir((root) => {
		const pi = createFakePi();
		assert.equal(registerTeamMemory(pi, { enabled: false, teamMemoryRoot: root }), false);
		assert.equal(pi.handlers.size, 0);
	});
});

test("rendered snapshot and change hint are domain-neutral without harness or game terms", () => {
	withTempDir((root) => {
		fs.writeFileSync(path.join(root, PINNED_FILENAME), "Keep reusable code concise.\n", "utf8");
		const prev = new Map();
		const next = scanTeamMemoryDir(root);
		const diff = diffSnapshots(prev, next);
		const combined = `${buildTeamMemorySnapshot(root)}\n${formatExternalChangeHint(diff)}`.toLowerCase();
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
			assert.ok(!combined.includes(forbidden), `forbidden term: ${forbidden}`);
		}
	});
});

test("buildTeamMemorySnapshot highlights shared code modules with age even when >MAX_INDEX_FILES notes exist", () => {
	withTempDir((root) => {
		const nowMs = 1_800_000_000_000;
		const libPath = path.join(root, "lib.js");
		fs.writeFileSync(libPath, "export const helper = 1;\n", "utf8");
		const oldSec = (nowMs - 7.5 * 3_600_000) / 1000;
		fs.utimesSync(libPath, oldSec, oldSec);

		const runShPath = path.join(root, "run.sh");
		fs.writeFileSync(runShPath, "#!/bin/sh\necho ok\n", "utf8");
		const recentSec = (nowMs - 20 * 60_000) / 1000;
		fs.utimesSync(runShPath, recentSec, recentSec);

		for (let i = 0; i < MAX_INDEX_FILES + 5; i += 1) {
			const p = path.join(root, `note_${i}.md`);
			fs.writeFileSync(p, "newer note\n", "utf8");
			const noteSec = (nowMs - 10_000 - i * 1000) / 1000;
			fs.utimesSync(p, noteSec, noteSec);
		}
		assert.ok(MAX_CODE_INDEX_FILES > 0);
		const snap = buildTeamMemorySnapshot(root, { nowMs });
		assert.ok(snap.includes("Shared code modules under ~/memory/team/ (2 file(s)):"));
		assert.ok(snap.includes("- ~/memory/team/lib.js ("));
		assert.ok(snap.includes("updated 7.5h ago)"));
		assert.ok(snap.includes("- ~/memory/team/run.sh ("));
		assert.ok(snap.includes("updated 20m ago)"));

		// Verify frozen epoch snapshot stays stable with injected `now`.
		const pi = createFakePi();
		let clock = nowMs;
		registerTeamMemory(pi, { enabled: true, teamMemoryRoot: root, now: () => clock });
		const initMsg = { role: "user", timestamp: 500, content: [{ type: "text", text: "Go." }] };
		const r1 = pi.emit("context", { type: "context", messages: [initMsg] });
		clock += 3_600_000;
		const r2 = pi.emit("context", { type: "context", messages: [initMsg] });
		assert.equal(r2.messages[0].content[0].text, r1.messages[0].content[0].text);
	});
});

test("skips staging filenames while keeping new.md, and suppresses python3 heredoc and multiline -c self-echo", () => {
	withTempDir((root) => {
		const fakeHome = path.join(root, "home");
		const teamDir = path.join(root, "team");
		const wsDir = path.join(root, "workspace");
		fs.mkdirSync(path.join(fakeHome, "memory"), { recursive: true });
		fs.mkdirSync(teamDir, { recursive: true });
		fs.mkdirSync(path.join(wsDir, "memory"), { recursive: true });
		fs.symlinkSync(teamDir, path.join(fakeHome, "memory", "team"));
		fs.symlinkSync(teamDir, path.join(wsDir, "memory", "team"));

		const prevHome = process.env.HOME;
		process.env.HOME = fakeHome;
		try {
			for (const skip of ["PINNED.new.md", "player3.md.new", "PINNED.new", "PINNED.md.bak", "draft.part"]) {
				fs.writeFileSync(path.join(teamDir, skip), "temp", "utf8");
			}
			fs.writeFileSync(path.join(teamDir, "new.md"), "legit", "utf8");
			const scanned = scanTeamMemoryDir(teamDir);
			for (const skip of ["PINNED.new.md", "player3.md.new", "PINNED.new", "PINNED.md.bak", "draft.part"]) {
				assert.ok(!scanned.has(skip), `should skip ${skip}`);
			}
			assert.ok(scanned.has("new.md"), "must keep new.md");

			// Exact s13 player3 L913 regression case.
			const l913Cmd = [
				"cat > ~/memory/team/PINNED.new.md <<'EOF'",
				"# Notes",
				"EOF",
				"python3 - <<'PY'",
				"p='~/memory/team/PINNED.md'",
				"s=open('~/memory/team/PINNED.new.md').read()",
				"open(p,'w').write(s)",
				"open('~/memory/team/player3.md','w').write('''# player3''')",
				"PY",
			].join("\n");
			const targets = extractSelfTeamWritePathsFromBash(l913Cmd, teamDir, wsDir);
			assert.ok(targets.has("PINNED.md"), "PINNED.md must be suppressed");
			assert.ok(targets.has("player3.md"), "player3.md must be suppressed");

			const pi = createFakePi();
			registerTeamMemory(pi, { enabled: true, teamMemoryRoot: teamDir, externalChangeHints: true });
			pi.emit("tool_call", { toolCallId: "py1", toolName: "bash", input: { command: l913Cmd } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "PINNED.md"), "updated pinned\n", "utf8");
			fs.writeFileSync(path.join(teamDir, "player3.md"), "updated p3\n", "utf8");
			fs.writeFileSync(path.join(teamDir, "player2.md"), "teammate note\n", "utf8");
			const res = pi.emit("tool_result", {
				toolCallId: "py1",
				toolName: "bash",
				input: { command: l913Cmd },
				content: [{ type: "text", text: "ok" }],
			}, { cwd: wsDir });
			assert.ok(res);
			assert.ok(res.content[0].text.includes("player2.md"));
			assert.ok(!res.content[0].text.includes("PINNED.md"));
			assert.ok(!res.content[0].text.includes("player3.md"));

			// Multi-line python3 -c write suppression.
			const multilineCmd = "python3 -c \"p='~/memory/team/status.md'\nopen(p, 'w').write('ok')\"";
			assert.ok(extractSelfTeamWritePathsFromBash(multilineCmd, teamDir, wsDir).has("status.md"));

			// Read-only python3 heredoc must NOT suppress teammate updates.
			const readOnlyPy = [
				"python3 - <<'PY'",
				"print(open('~/memory/team/PINNED.md').read())",
				"PY",
			].join("\n");
			assert.equal(extractSelfTeamWritePathsFromBash(readOnlyPy, teamDir, wsDir).size, 0);
			pi.emit("tool_call", { toolCallId: "py2", toolName: "bash", input: { command: readOnlyPy } }, { cwd: wsDir });
			fs.writeFileSync(path.join(teamDir, "PINNED.md"), "teammate pinned v2\n", "utf8");
			const roRes = pi.emit("tool_result", {
				toolCallId: "py2",
				toolName: "bash",
				input: { command: readOnlyPy },
				content: [{ type: "text", text: "printed" }],
			}, { cwd: wsDir });
			assert.ok(roRes);
			assert.ok(roRes.content[0].text.includes("PINNED.md"));
		} finally {
			if (prevHome === undefined) {
				delete process.env.HOME;
			} else {
				process.env.HOME = prevHome;
			}
		}
	});
});

test("scanTeamMemoryDir scans >80 files keeping PINNED.md & newest, and preserves head+tail of long PINNED.md", () => {
	withTempDir((root) => {
		for (let i = 0; i < 80; i += 1) {
			const name = `a_${String(i).padStart(2, "0")}.md`;
			const filePath = path.join(root, name);
			fs.writeFileSync(filePath, `old ${i}`);
			const oldDate = new Date(Date.now() - 3600_000 - (80 - i) * 1000);
			fs.utimesSync(filePath, oldDate, oldDate);
		}
		const newest = path.join(root, "z_newest.md");
		fs.writeFileSync(newest, "latest note");
		const pinnedText =
			"HEAD_MARKER_START\n" +
			"middle line\n".repeat(700) +
			"\nTAIL_MARKER_RECENT_UPDATE";
		fs.writeFileSync(path.join(root, PINNED_FILENAME), pinnedText, "utf8");

		const scanned = scanTeamMemoryDir(root);
		assert.ok(scanned.has(PINNED_FILENAME));
		assert.ok(scanned.has("z_newest.md"));
		assert.equal(scanned.size, 82);

		const snap = buildTeamMemorySnapshot(root);
		assert.ok(snap.includes("PINNED.md"));
		assert.ok(snap.includes("z_newest.md"));
		assert.ok(snap.includes("HEAD_MARKER_START"));
		assert.ok(snap.includes("TAIL_MARKER_RECENT_UPDATE"));
		assert.ok(snap.includes("truncated at 6000 chars"));
	});
});

test("buildTeamMemorySnapshot falls back to latest top-level shared note when PINNED.md is absent", () => {
	withTempDir((root) => {
		const nowSec = Math.floor(Date.now() / 1000);
		const oldNote = path.join(root, "world.md");
		fs.writeFileSync(oldNote, "OLDER_WORLD_NOTE", "utf8");
		fs.utimesSync(oldNote, nowSec - 120, nowSec - 120);

		const newNote = path.join(root, "NOTES.md");
		const longFallback = `FALLBACK_HEAD\n${"line content\n".repeat(700)}FALLBACK_TAIL`;
		fs.writeFileSync(newNote, longFallback, "utf8");
		fs.utimesSync(newNote, nowSec - 60, nowSec - 60);

		// Newer code module and subdirectory note must NOT be selected as fallback.
		const codeFile = path.join(root, "helper.js");
		fs.writeFileSync(codeFile, "CODE_ONLY_DO_NOT_INLINE", "utf8");
		fs.utimesSync(codeFile, nowSec - 10, nowSec - 10);
		fs.mkdirSync(path.join(root, "sub"), { recursive: true });
		const subNote = path.join(root, "sub", "deep.md");
		fs.writeFileSync(subNote, "SUBDIR_NOTE_DO_NOT_INLINE", "utf8");
		fs.utimesSync(subNote, nowSec - 5, nowSec - 5);

		const snap = buildTeamMemorySnapshot(root);
		assert.ok(snap.includes("Latest shared note (~/memory/team/NOTES.md):"));
		assert.ok(snap.includes("FALLBACK_HEAD"));
		assert.ok(snap.includes("FALLBACK_TAIL"));
		assert.ok(snap.includes("truncated at 6000 chars; read ~/memory/team/NOTES.md for full file"));
		assert.ok(!snap.includes("OLDER_WORLD_NOTE"));
		assert.ok(!snap.includes("CODE_ONLY_DO_NOT_INLINE"));
		assert.ok(!snap.includes("SUBDIR_NOTE_DO_NOT_INLINE"));

		const lowered = snap.toLowerCase();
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
			assert.ok(!lowered.includes(forbidden), `forbidden term in fallback snapshot: ${forbidden}`);
		}

		// When a .txt note is newer than NOTES.md, the newer .txt wins.
		const txtNote = path.join(root, "status.txt");
		fs.writeFileSync(txtNote, "NEWER_TXT_NOTE", "utf8");
		fs.utimesSync(txtNote, nowSec, nowSec);
		const snapTxt = buildTeamMemorySnapshot(root);
		assert.ok(snapTxt.includes("Latest shared note (~/memory/team/status.txt):"));
		assert.ok(snapTxt.includes("NEWER_TXT_NOTE"));
		assert.ok(!snapTxt.includes("FALLBACK_HEAD"));
	});
});

test("PINNED.md takes precedence over newer NOTES.md without duplicating NOTES.md content", () => {
	withTempDir((root) => {
		const nowSec = Math.floor(Date.now() / 1000);
		const pinnedPath = path.join(root, PINNED_FILENAME);
		fs.writeFileSync(pinnedPath, "PINNED_WINS_CONTENT", "utf8");
		fs.utimesSync(pinnedPath, nowSec - 120, nowSec - 120);

		const notesPath = path.join(root, "NOTES.md");
		fs.writeFileSync(notesPath, "NEWER_NOTES_CONTENT", "utf8");
		fs.utimesSync(notesPath, nowSec, nowSec);

		const snap = buildTeamMemorySnapshot(root);
		assert.ok(snap.includes("Pinned shared memory (~/memory/team/PINNED.md):"));
		assert.ok(snap.includes("PINNED_WINS_CONTENT"));
		assert.ok(!snap.includes("Latest shared note"));
		assert.ok(!snap.includes("NEWER_NOTES_CONTENT"));
	});
});

test("registerTeamMemory freezes fallback note snapshot mid-epoch and refreshes on compaction", () => {
	withTempDir((root) => {
		const notesPath = path.join(root, "NOTES.md");
		fs.writeFileSync(notesPath, "Fallback v1.", "utf8");
		const pi = createFakePi();
		assert.equal(registerTeamMemory(pi, { enabled: true, teamMemoryRoot: root }), true);

		const initialMsg = {
			role: "user",
			timestamp: 1001,
			content: [{ type: "text", text: "Begin." }],
		};
		const r1 = pi.emit("context", { type: "context", messages: [initialMsg] });
		const snap1 = r1.messages[0].content[0].text;
		assert.ok(snap1.includes("Latest shared note (~/memory/team/NOTES.md):"));
		assert.ok(snap1.includes("Fallback v1."));

		fs.writeFileSync(notesPath, "Fallback v2.", "utf8");
		const r2 = pi.emit("context", { type: "context", messages: [initialMsg] });
		assert.equal(r2.messages[0].content[0].text, snap1);

		const compact1 = {
			role: "compactionSummary",
			fromId: "c-1",
			timestamp: 2001,
			summary: "## Goal\nContinue.",
		};
		const c1 = pi.emit("context", { type: "context", messages: [compact1] });
		assert.ok(c1.messages[0].summary.includes("Fallback v2."));
		assert.ok(!c1.messages[0].summary.includes("Fallback v1."));
	});
});

test("buildTeamMemorySnapshot warns only when PINNED.md is absent and file count exceeds threshold", () => {
	withTempDir((root) => {
		for (let i = 0; i < FRAGMENTED_NO_PINNED_THRESHOLD; i += 1) {
			fs.writeFileSync(path.join(root, `day_${String(i).padStart(2, "0")}.md`), `note ${i}`, "utf8");
		}
		const atThreshold = buildTeamMemorySnapshot(root);
		assert.ok(!atThreshold.includes("is absent while"));

		fs.writeFileSync(path.join(root, "day_extra.md"), "extra note", "utf8");
		const overThreshold = buildTeamMemorySnapshot(root);
		assert.ok(overThreshold.includes(`~/memory/team/${PINNED_FILENAME} is absent while ${FRAGMENTED_NO_PINNED_THRESHOLD + 1} shared files exist`));
		const lowered = overThreshold.toLowerCase();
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
			assert.ok(!lowered.includes(forbidden), `forbidden term in fragmented note: ${forbidden}`);
		}

		fs.writeFileSync(path.join(root, PINNED_FILENAME), "Pinned summary.", "utf8");
		const withPinned = buildTeamMemorySnapshot(root);
		assert.ok(!withPinned.includes("is absent while"));
	});
});

test("buildPrivateMemoryIndex caps at MAX_PRIVATE_INDEX_FILES and registerTeamMemory freezes combined and private-only snapshots", () => {
	withTempDir((outer) => {
		const teamDir = path.join(outer, "team");
		const privDir = path.join(outer, "private");
		fs.mkdirSync(teamDir, { recursive: true });
		fs.mkdirSync(privDir, { recursive: true });

		// Empty dir returns empty string.
		assert.equal(buildPrivateMemoryIndex(privDir), "");

		const nowSec = Math.floor(Date.now() / 1000);
		for (let i = 0; i < MAX_PRIVATE_INDEX_FILES + 3; i += 1) {
			const fp = path.join(privDir, `note_${String(i).padStart(2, "0")}.md`);
			fs.writeFileSync(fp, `priv ${i}`, "utf8");
			fs.utimesSync(fp, nowSec - (20 - i) * 60, nowSec - (20 - i) * 60);
		}
		const idx = buildPrivateMemoryIndex(privDir, { nowMs: nowSec * 1000 });
		assert.ok(idx.startsWith(PRIVATE_SNAPSHOT_START));
		assert.ok(idx.endsWith(PRIVATE_SNAPSHOT_END));
		assert.ok(idx.includes(`(${MAX_PRIVATE_INDEX_FILES + 3} file(s))`));
		assert.ok(idx.includes(`note_${String(MAX_PRIVATE_INDEX_FILES + 2).padStart(2, "0")}.md`));
		assert.ok(idx.includes("(+3 more)"));
		assert.ok(!idx.includes("note_00.md"));
		const lowered = idx.toLowerCase();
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
			assert.ok(!lowered.includes(forbidden), `forbidden term in private index: ${forbidden}`);
		}

		// Combined shared + private snapshot freezes per epoch.
		fs.writeFileSync(path.join(teamDir, PINNED_FILENAME), "Shared pinned.", "utf8");
		const pi = createFakePi();
		assert.equal(
			registerTeamMemory(pi, { enabled: true, teamMemoryRoot: teamDir, privateMemoryRoot: privDir }),
			true,
		);
		const msg0 = { role: "user", timestamp: 100, content: [{ type: "text", text: "Start" }] };
		const r1 = pi.emit("context", { messages: [msg0] });
		const t1 = r1.messages[0].content[0].text;
		assert.ok(t1.includes(TEAM_SNAPSHOT_START));
		assert.ok(t1.includes(PRIVATE_SNAPSHOT_START));
		fs.writeFileSync(path.join(privDir, "later.md"), "new", "utf8");
		const r2 = pi.emit("context", { messages: [msg0] });
		assert.equal(r2.messages[0].content[0].text, t1);

		const compact1 = { role: "compactionSummary", fromId: "c-priv-1", timestamp: 200, summary: "Sum." };
		const c1 = pi.emit("context", { messages: [compact1] });
		assert.ok(c1.messages[0].summary.includes("later.md"));

		// Private-only mode works when shared memory is disabled.
		const piPriv = createFakePi();
		assert.equal(
			registerTeamMemory(piPriv, { enabled: false, teamMemoryRoot: null, privateMemoryRoot: privDir }),
			true,
		);
		const rp = piPriv.emit("context", { messages: [msg0] });
		assert.ok(rp.messages[0].content[0].text.includes(PRIVATE_SNAPSHOT_START));
		assert.ok(!rp.messages[0].content[0].text.includes(TEAM_SNAPSHOT_START));
	});
});
