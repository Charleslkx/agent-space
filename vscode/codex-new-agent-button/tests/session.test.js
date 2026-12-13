const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

for (const scenario of ["long", "中文", "cancel", "error"]) {
  test(scenario, async () => {
    const label = scenario === "long" ? "preview ".repeat(30) : "中文标题";
    const patterns = { "/local/abc": "已有标签" };
    const updates = [], commands = [], errors = [];
    let items;
    const vscode = {
      ConfigurationTarget: { Global: 1 },
      ViewColumn: { Active: -1 },
      Uri: { parse: (uri) => new URL(uri) },
      workspace: {
        getConfiguration: () => ({
          get: (key, fallback) => key.endsWith(".patterns") ? patterns : fallback,
          update: (...args) => updates.push(args),
        }),
      },
      window: {
        tabGroups: { all: [] },
        showQuickPick(list) {
          items = list;
          return scenario === "cancel" ? undefined : list[0];
        },
        showErrorMessage: (message) => errors.push(message),
      },
      commands: {
        executeCommand(...args) {
          commands.push(args);
          if (scenario === "error") throw new Error("open failed");
        },
      },
    };
    const mocks = {
      vscode,
      "node:fs": { readdirSync: () => ["state_1.sqlite"] },
      "node:os": { homedir: () => "/example" },
      "node:path": require("node:path"),
      "node:child_process": {
        execFile(command, args, options, callback) {
          const rows = args.includes("-readonly") ? [{ id: "abc", label, recency_at_ms: 0 }] : [];
          callback(null, JSON.stringify(rows), "");
        },
      },
    };
    const module = { exports: {} };
    vm.runInNewContext(fs.readFileSync(require.resolve("../extension.js"), "utf8"), {
      module, require: (name) => mocks[name], process: { env: {} },
    });
    await module.exports.resumeSession();
    assert.equal(items[0].label, label.slice(0, 120));
    assert.equal(updates.length, 0);
    assert.deepEqual(patterns, { "/local/abc": "已有标签" });
    assert.equal(commands.length, scenario === "cancel" ? 0 : 1);
    if (commands.length) {
      const [command, uri, editor, options] = commands[0];
      assert.equal(command, "vscode.openWith");
      assert.equal(uri.href, "openai-codex://route/local/abc");
      assert.equal(editor, "chatgpt.conversationEditor");
      assert.deepEqual({ ...options }, { preview: false, viewColumn: -1 });
    }
    assert.equal(errors.length, scenario === "error" ? 1 : 0);
    if (errors.length) assert.match(errors[0], /open failed/);
  });
}
