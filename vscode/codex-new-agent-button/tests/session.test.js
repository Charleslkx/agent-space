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

function mockUri(raw) {
  const url = new URL(raw);
  return {
    scheme: url.protocol.replace(/:$/, ""),
    path: url.pathname,
    href: url.href,
  };
}

function loadExtension({
  closeAllowed = true,
  openTabUris = [],
  activeTabUri = null,
  lockResults = [],
  configOverrides = {},
  availableCommands = ["workbench.action.restartExtensionHost", "workbench.action.reloadWindow"],
  warningChoice = undefined,
} = {}) {
  const executedCommands = [];
  const closedTabs = [];
  const warnings = [];
  const infos = [];
  const errors = [];
  const tabs = openTabUris.map((uri) => ({ input: { uri: mockUri(uri) } }));

  const vscode = {
    ConfigurationTarget: { Global: 1 },
    ViewColumn: { Active: -1 },
    Uri: { parse: (uri) => mockUri(uri) },
    workspace: {
      getConfiguration: () => ({
        get: (key, fallback) => (key in configOverrides ? configOverrides[key] : fallback),
        inspect: () => ({}),
        update: async () => {},
      }),
    },
    window: {
      tabGroups: {
        get all() {
          return [{ tabs }];
        },
        get activeTabGroup() {
          return {
            activeTab: activeTabUri ? { input: { uri: mockUri(activeTabUri) } } : tabs[0],
          };
        },
        async close(toClose) {
          if (!closeAllowed) return false;
          for (const t of toClose) {
            closedTabs.push(t);
            const idx = tabs.indexOf(t);
            if (idx >= 0) tabs.splice(idx, 1);
          }
          return true;
        },
        onDidChangeTabs: () => ({ dispose() {} }),
      },
      showQuickPick: async (list) => list[0],
      showWarningMessage: async (message, ...actions) => {
        warnings.push({ message, actions });
        return warningChoice;
      },
      showInformationMessage: async (message, ...actions) => {
        infos.push({ message, actions });
        return warningChoice;
      },
      showErrorMessage: (message) => errors.push(message),
    },
    commands: {
      registerCommand: () => ({ dispose() {} }),
      getCommands: async () => availableCommands,
      executeCommand: async (...args) => {
        executedCommands.push(args);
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
        if (args.includes("-readonly")) {
          callback(null, JSON.stringify([{ id: "sess-1", label: "Test", recency_at_ms: 0 }]), "");
          return;
        }
        callback(null, JSON.stringify(lockResults), "");
      },
    },
  };

  const mod = { exports: {} };
  vm.runInNewContext(fs.readFileSync(require.resolve("../extension.js"), "utf8"), {
    module: mod,
    require: (name) => mocks[name],
    process: { env: {}, pid: 9999 },
  });

  return { exports: mod.exports, executedCommands, closedTabs, warnings, infos, errors };
}

test("exitSession restarts extension host when live lock is owned by current host and no other Codex tabs remain", async () => {
  const ctx = loadExtension({
    openTabUris: ["openai-codex://route/local/sess-1"],
    lockResults: [
      {
        id: "sess-1",
        status: "live",
        holders: [{ pid: 10001, command: "codex", ownedByCurrentHost: true }],
      },
    ],
  });

  const result = await ctx.exports.exitSession("sess-1");
  assert.equal(ctx.closedTabs.length, 1);
  assert.equal(result.action, "restarted");
  assert.deepEqual(ctx.executedCommands, [["workbench.action.restartExtensionHost"]]);
});

test("exitSession does not auto-restart when other Codex tabs are still open", async () => {
  const ctx = loadExtension({
    openTabUris: [
      "openai-codex://route/local/sess-1",
      "openai-codex://route/local/sess-2",
    ],
    lockResults: [
      {
        id: "sess-1",
        status: "live",
        holders: [{ pid: 10001, command: "codex", ownedByCurrentHost: true }],
      },
    ],
  });

  const result = await ctx.exports.exitSession("sess-1");
  assert.equal(ctx.closedTabs.length, 1);
  assert.equal(result.action, "needsRestart");
  assert.equal(result.remainingOpen, 1);
  assert.equal(ctx.executedCommands.length, 0);
});

test("exitSession reports external holder without restarting extension host", async () => {
  const ctx = loadExtension({
    openTabUris: ["openai-codex://route/local/sess-1"],
    lockResults: [
      {
        id: "sess-1",
        status: "live",
        holders: [{ pid: 4242, command: "codex", ownedByCurrentHost: false }],
      },
    ],
  });

  const result = await ctx.exports.exitSession("sess-1");
  assert.equal(result.action, "heldByOther");
  assert.equal(ctx.executedCommands.length, 0);
});

test("exitSession falls back to reloadWindow when restartExtensionHost is unavailable", async () => {
  const ctx = loadExtension({
    openTabUris: ["openai-codex://route/local/sess-1"],
    availableCommands: ["workbench.action.reloadWindow"],
    lockResults: [
      {
        id: "sess-1",
        status: "live",
        holders: [{ pid: 10001, command: "codex", ownedByCurrentHost: true }],
      },
    ],
  });

  const result = await ctx.exports.exitSession("sess-1");
  assert.equal(result.action, "restarted");
  assert.deepEqual(ctx.executedCommands, [["workbench.action.reloadWindow"]]);
});

test("exitSession respects restartHostToReleaseLocks=false", async () => {
  const ctx = loadExtension({
    openTabUris: ["openai-codex://route/local/sess-1"],
    configOverrides: { restartHostToReleaseLocks: false },
    lockResults: [
      {
        id: "sess-1",
        status: "live",
        holders: [{ pid: 10001, command: "codex", ownedByCurrentHost: true }],
      },
    ],
  });

  const result = await ctx.exports.exitSession("sess-1");
  assert.equal(result.action, "needsRestart");
  assert.equal(ctx.executedCommands.length, 0);
});

test("releaseAllStaleLocks prompts and restarts extension host for locks owned by current host", async () => {
  const ctx = loadExtension({
    warningChoice: "重启扩展宿主",
    lockResults: [
      { id: "stale-1", status: "released" },
      {
        id: "live-1",
        status: "live",
        holders: [{ pid: 10001, command: "codex", ownedByCurrentHost: true }],
      },
    ],
  });

  await ctx.exports.releaseAllStaleLocks();
  assert.equal(ctx.warnings.length, 1);
  assert.deepEqual(ctx.executedCommands, [["workbench.action.restartExtensionHost"]]);
});

test("resumeSession opens directly without warning when live lock is owned only by current host", async () => {
  const ctx = loadExtension({
    lockResults: [
      {
        id: "sess-1",
        status: "live",
        holders: [{ pid: 10001, command: "codex", ownedByCurrentHost: true }],
      },
    ],
  });

  await ctx.exports.resumeSession();
  assert.equal(ctx.warnings.length, 0);
  assert.equal(ctx.executedCommands.length, 1);
  assert.equal(ctx.executedCommands[0][0], "vscode.openWith");
});

test("cancelled tab close stops session cleanup and resume", async () => {
  const { exports: extension, executedCommands } = loadExtension({
    openTabUris: ["openai-codex://route/local/sess-1"],
    closeAllowed: false,
    warningChoice: "先退出再打开",
    lockResults: [{ id: "sess-1", status: "live", holders: [] }],
  });
  const result = await extension.exitSession("sess-1");
  assert.equal(result.action, "cancelled");
  assert.equal(result.locks.length, 0);
  await extension.resumeSession();
  assert.equal(executedCommands.length, 0);
});

test("Python fallback never creates a missing session database", async (t) => {
  const home = fs.mkdtempSync(require("node:path").join(require("node:os").tmpdir(), "session-"));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const mod = { exports: {} };
  vm.runInNewContext(fs.readFileSync(require.resolve("../extension.js"), "utf8"), {
    module: mod,
    process: { env: { CODEX_HOME: home } },
    require(name) {
      if (name === "vscode") return {};
      if (name !== "node:child_process") return require(name);
      return {
        execFile(cmd, args, options, done) {
          if (args.includes("-readonly")) return done({ code: "ENOENT" });
          require(name).execFile(cmd, args, options, done);
        },
      };
    },
  });
  const database = require("node:path").join(home, "state_1.sqlite");
  await assert.rejects(mod.exports.querySessions(database), /unable to open database/);
  assert.equal(fs.existsSync(database), false);
});
