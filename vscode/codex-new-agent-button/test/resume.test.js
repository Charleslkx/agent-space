const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const { compileFunction } = require("node:vm");

test("resume opens the selected session without saving its preview in settings", async () => {
  const session = {
    id: "example-session",
    label: "A".repeat(120) + " long preview",
    cwd: "example",
    recency_at_ms: 0,
  };
  const commands = [];
  const writes = [];
  const vscode = {
    ConfigurationTarget: { Global: 1 },
    Uri: { parse: (href) => ({ href, path: new URL(href).pathname }) },
    ViewColumn: { Active: -1 },
    commands: { executeCommand: (...args) => commands.push(args) },
    window: {
      tabGroups: { all: [] },
      showQuickPick([item]) {
        assert.equal(item.label, "A".repeat(120));
        return item;
      },
      showErrorMessage: (message) => assert.fail(message),
    },
    workspace: {
      getConfiguration: () => ({
        get: () => ({ "*.txt": "Text" }),
        update: (...args) => writes.push(args),
      }),
    },
  };
  const mocks = {
    vscode,
    "node:fs": { readdirSync: () => ["state_1.sqlite"] },
    "node:child_process": {
      execFile(command, args, options, callback) {
        const rows = args.includes("-readonly") ? [session] : [];
        callback(null, JSON.stringify(rows), "");
      },
    },
  };
  const source = readFileSync(require.resolve("../extension.js"), "utf8");
  const extension = {};
  const load = compileFunction(source, ["module", "require"]);
  load(extension, (id) => mocks[id] ?? require(id));

  await extension.exports.resumeSession();

  assert.equal(commands.length, 1);
  const [command, uri, editor] = commands[0];
  assert.equal(command, "vscode.openWith");
  assert.equal(uri.href, "openai-codex://route/local/example-session");
  assert.equal(editor, "chatgpt.conversationEditor");
  assert.equal(writes.length, 0);
});
