import assert from "node:assert/strict";
import test from "node:test";

import {
	HEAD_KEEP_CHARS,
	HYGIENE_MARKER,
	MAX_MODIFIED_FILES,
	MAX_PREVIOUS_SUMMARY_CHARS,
	MAX_READ_FILES,
	TAIL_KEEP_CHARS,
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
		messagesToSummarize: [],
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
	assert.ok(first.length < MAX_PREVIOUS_SUMMARY_CHARS + 600);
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
		messagesToSummarize: [],
		previousSummary: "## Goal\nWin.\n\n<read-files>\n/workspace/old.js\n</read-files>",
	};
	const result = handler({ preparation: prep });
	assert.equal(result, undefined);
	assert.equal(prep.fileOps.read.size, 0);
	assert.ok(!prep.previousSummary.includes("<read-files>"));
	assert.ok(prep.previousSummary.includes(HYGIENE_MARKER));
});
