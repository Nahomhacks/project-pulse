import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = fs.readFileSync(path.join(root, "project_pulse", "web", "assets", "app.js"), "utf8");
const html = fs.readFileSync(path.join(root, "project_pulse", "web", "index.html"), "utf8");
const css = fs.readFileSync(path.join(root, "project_pulse", "web", "assets", "styles.css"), "utf8");

const htmlIds = [...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]);
assert.equal(new Set(htmlIds).size, htmlIds.length, "HTML IDs must be unique");
for (const match of source.matchAll(/\$\("#([^"]+)"\)/g)) {
  assert.ok(htmlIds.includes(match[1]), `app.js references missing #${match[1]}`);
}
assert.equal(/(?:src|href)\s*=\s*["']https?:\/\//i.test(`${html}\n${source}\n${css}`), false);

class FakeClassList {
  add() {}
  remove() {}
  toggle() {}
}

class FakeElement {
  constructor() {
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.value = "";
    this.textContent = "";
    this.innerHTML = "";
    this.dataset = {};
    this.classList = new FakeClassList();
    this.style = { setProperty() {} };
    this.listeners = new Map();
  }

  addEventListener(name, listener) { this.listeners.set(name, listener); }
  append() {}
  contains() { return false; }
  focus() { document.activeElement = this; }
  blur() { document.activeElement = null; }
  closest() { return this; }
  remove() {}
  replaceChildren() {}
  scrollIntoView() {}
  select() {}
  setAttribute() {}
  querySelector() { return null; }
}

const elements = new Map();
const elementFor = (selector) => {
  if (!elements.has(selector)) elements.set(selector, new FakeElement());
  return elements.get(selector);
};
const filterButtons = ["all", "rescue", "dirty", "remote"].map((filter) => {
  const element = new FakeElement();
  element.dataset.filter = filter;
  return element;
});
const metricButtons = ["rescue", "dirty", "remote"].map((filter) => {
  const element = new FakeElement();
  element.dataset.metricFilter = filter;
  return element;
});
const densityButtons = ["comfortable", "compact"].map((density) => {
  const element = new FakeElement();
  element.dataset.density = density;
  return element;
});

const preferenceValues = new Map([
  ["pulse-filter", "rescue"],
  ["pulse-sort", "name"],
  ["pulse-density", "corrupt-value"],
]);

const document = {
  activeElement: null,
  addEventListener() {},
  body: new FakeElement(),
  documentElement: new FakeElement(),
  createElement: () => new FakeElement(),
  execCommand: () => true,
  querySelector: (selector) => elementFor(selector),
  querySelectorAll: (selector) => {
    if (selector === "[data-filter]") return filterButtons;
    if (selector === "[data-metric-filter]") return metricButtons;
    if (selector === "[data-density]") return densityButtons;
    return [];
  },
};
document.documentElement.dataset = {};
document.documentElement.style = { colorScheme: "", setProperty() {} };

const context = vm.createContext({
  Blob,
  CSS: { escape: (value) => String(value) },
  Date,
  Error,
  Intl,
  Map,
  Number,
  Promise,
  Set,
  String,
  URL: { createObjectURL: () => "blob:test", revokeObjectURL() {} },
  console,
  document,
  fetch: () => new Promise(() => {}),
  localStorage: {
    getItem: (key) => preferenceValues.get(key) ?? null,
    setItem: (key, value) => preferenceValues.set(key, value),
  },
  navigator: { clipboard: { writeText: async () => {} } },
});
context.window = {
  addEventListener() {},
  clearInterval() {},
  clearTimeout() {},
  matchMedia: () => ({ matches: false }),
  setInterval: () => 1,
  setTimeout: () => 1,
};

vm.runInContext(source, context, { filename: "app.js" });

assert.equal(vm.runInContext("state.filter", context), "rescue");
assert.equal(vm.runInContext("state.sort", context), "name");
assert.equal(vm.runInContext("state.density", context), "comfortable");

const repo = ({ id, name, repoPath, commits, changes, remotes, remoteNames, score, branch }) => ({
  id,
  name,
  path: repoPath,
  attention_score: score,
  attention_level: score >= 70 ? "rescue" : score >= 40 ? "high" : score >= 15 ? "watch" : "steady",
  status: {
    total: changes,
    staged: 0,
    unstaged: changes,
    untracked: 0,
    conflicted: 0,
    truncated: false,
    paths: Array.from({ length: changes }, (_, index) => ({ code: " M", path: `path-${index}.txt` })),
  },
  content: {
    file_count: Math.max(1, changes),
    total_bytes: changes * 100,
    has_readme: true,
    has_tests: false,
    has_ci: false,
    has_license: false,
    has_gitignore: true,
    languages: [{ name: "Text", files: Math.max(1, changes) }],
  },
  git: {
    branch,
    commit_count: commits,
    remote_count: remotes,
    remote_name: remoteNames[0] || null,
    remote_names: [...remoteNames, "empty-section"],
    configured_remote_names: remoteNames,
    remote_evidence_verified: true,
  },
  untracked_bytes: changes * 100,
  factors: score ? [{ label: "Evidence", detail: "A real factor.", weight: score, severity: "high" }] : [],
  strengths: score ? [] : ["Clean working tree"],
  next_action: {
    code: "review_evidence",
    title: `Review ${name}`,
    description: "Review local evidence.",
    commands: [`git status # ${id}`],
    caution: null,
    optional_steps: [],
  },
});

context.fixture = {
  version: 1,
  root: "C:\\Work",
  scanned_at: "2026-08-30T12:00:00Z",
  duration_ms: 42,
  headline: "Review local evidence.",
  discovery_truncated: false,
  discovery_incomplete: false,
  total_projects_is_lower_bound: false,
  errors: [],
  discovery_warnings: [],
  evidence_warnings: [],
  summary: {
    total_projects: 4,
    analyzed_projects: 4,
    failed_projects: 0,
    unscanned_projects: 0,
    rescue_projects: 1,
    watch_projects: 2,
    unborn_projects: 1,
    dirty_projects: 2,
    remote_projects: 2,
    remote_evidence_unverified_projects: 0,
    protected_projects: 0,
    backup_coverage: 0,
    visible_untracked_bytes: 1500,
    visible_changes: 15,
    local_only_commits: 0,
    zero_commit_projects: 2,
  },
  repositories: [
    repo({ id: "a", name: "Zebra", repoPath: "C:\\Work\\Alpha Path", commits: 0, changes: 5, remotes: 0, remoteNames: [], score: 80, branch: "needle-branch" }),
    repo({ id: "b", name: "Alpha", repoPath: "C:\\Work\\Bravo", commits: 1, changes: 10, remotes: 1, remoteNames: ["backup"], score: 50, branch: "main" }),
    repo({ id: "c", name: "Beta", repoPath: "C:\\Work\\Charlie", commits: 0, changes: 0, remotes: 2, remoteNames: ["origin", "offsite"], score: 0, branch: "main" }),
    repo({ id: "d", name: "Gamma", repoPath: "C:\\Work\\Delta", commits: 1, changes: 0, remotes: 0, remoteNames: [], score: 10, branch: "main" }),
  ],
};
vm.runInContext("state.data = fixture", context);
vm.runInContext("validateScanPayload(fixture)", context);

const jsonResult = (expression) => JSON.parse(vm.runInContext(`JSON.stringify(${expression})`, context));

assert.deepEqual(jsonResult("filteredRepos().map((item) => item.id)"), ["c", "a"]);
vm.runInContext("state.query = 'alpha path'", context);
assert.deepEqual(jsonResult("filteredRepos().map((item) => item.id)"), ["a"]);
vm.runInContext("state.query = 'needle'", context);
assert.deepEqual(jsonResult("filteredRepos().map((item) => item.id)"), []);

vm.runInContext("state.filter = 'all'; state.query = ''; state.sort = 'changes'", context);
assert.deepEqual(jsonResult("filteredRepos().map((item) => item.id)"), ["b", "a", "d", "c"]);
vm.runInContext("state.filter = 'remote'; state.sort = 'name'", context);
assert.deepEqual(jsonResult("filteredRepos().map((item) => item.id)"), ["b", "c"]);

const exported = jsonResult("visibleExportPayload()");
assert.equal(exported.scope, "Currently visible/filtered project set at export time.");
assert.deepEqual(exported.projects.map((item) => item.name), ["Alpha", "Beta"]);
assert.deepEqual(exported.projects[0].configured_remotes.names, ["backup"]);
assert.deepEqual(exported.projects[1].configured_remotes.names, ["origin", "offsite"]);
assert.equal(exported.projects[0].recommended_next_move.commands[0], "git status # b");

assert.equal(vm.runInContext("optionalPlan(state.data.repositories[0]).commands.length", context), 0);
vm.runInContext("delete state.data.repositories[3].next_action.optional_steps", context);
assert.equal(vm.runInContext("optionalPlan(state.data.repositories[3]).commands.length", context), 2);
assert.match(vm.runInContext("optionalPlan(state.data.repositories[3]).commands[1]", context), /push -u -- origin/);
vm.runInContext(`state.data.repositories[0].next_action.optional_steps = [{
  title: "Attach backup",
  description: "Only after review.",
  commands: ["git push -- origin needle-branch"],
  caution: "Verify destination visibility before pushing."
}]; renderOptionalCommands(state.data.repositories[0], { expanded: true })`, context);
assert.equal(elementFor("#optional-caution").hidden, false);
assert.equal(elementFor("#optional-caution").textContent, "Verify destination visibility before pushing.");
vm.runInContext("state.filter = 'all'; state.query = ''; state.sort = 'name'", context);
const cautionExport = jsonResult("visibleExportPayload()");
const zebraExport = cautionExport.projects.find((item) => item.name === "Zebra");
assert.equal(zebraExport.recommended_next_move.optional_caution, "Verify destination visibility before pushing.");

vm.runInContext("state.data.repositories[3].git.remote_evidence_verified = false; state.data.summary.remote_evidence_unverified_projects = 1", context);
assert.equal(vm.runInContext("remoteDisplay(state.data.repositories[3])", context), "unverified");
assert.match(vm.runInContext("repoCard(state.data.repositories[3])", context), /remote unverified/);
assert.doesNotMatch(vm.runInContext("repoCard(state.data.repositories[3])", context), /no remote/);
assert.equal(vm.runInContext("fallbackOptionalCommands(state.data.repositories[3]).length", context), 0);
vm.runInContext("state.filter = 'remote'; state.query = ''; state.sort = 'name'", context);
assert.deepEqual(jsonResult("filteredRepos().map((item) => item.id)"), ["b", "c"]);
vm.runInContext("state.filter = 'all'; renderOverview()", context);
assert.equal(elementFor("#metric-remote").textContent, "2/3");
assert.equal(elementFor("#metric-remote-note").textContent, "1 remote check unverified");
const unverifiedExport = jsonResult("visibleExportPayload().projects.find((item) => item.name === 'Gamma')");
assert.equal(unverifiedExport.configured_remotes.verified, false);
assert.equal(unverifiedExport.configured_remotes.count, null);
assert.equal(vm.runInContext("exportReport.toString().includes('fetch(')", context), false);

vm.runInContext("state.filter = 'all'; state.query = 'no-such-project'; state.sort = 'risk'; state.selectedId = 'a'; renderQueue()", context);
assert.equal(elementFor("#empty-state").hidden, false);
assert.equal(elementFor("#clear-filters").hidden, false);
assert.equal(elementFor("#detail-placeholder").hidden, false);

vm.runInContext("state.query = ''; state.sort = 'changes'; state.selectedId = 'a'; renderQueue()", context);
assert.equal(elementFor("#detail-position").textContent, "PRIORITY 02");
for (const id of ["a", "b", "d", "c"]) {
  context.selection = id;
  vm.runInContext("state.selectedId = selection; renderQueue()", context);
  assert.equal(elementFor("#detail-content").hidden, false);
}
assert.match(elementFor("#factor-list").innerHTML, /No active risk factor was scored/);

context.longPaths = Array.from({ length: 250 }, (_, index) => ({ code: "??", path: `large-${index}.bin` }));
vm.runInContext("state.data.repositories[1].status.paths = longPaths; state.selectedId = 'b'; state.changedPathPages.clear(); renderQueue()", context);
assert.equal(elementFor("#changed-pagination").hidden, false);
assert.equal((elementFor("#changed-list").innerHTML.match(/<li>/g) || []).length, 100);
vm.runInContext("moveChangedPathPage(1)", context);
assert.equal(elementFor("#changed-page-status").textContent, "Page 2 of 3");
assert.match(elementFor("#changed-list").innerHTML, /large-100\.bin/);

context.emptyFixture = {
  ...context.fixture,
  repositories: [],
  summary: {
    ...context.fixture.summary,
    total_projects: 0,
    analyzed_projects: 0,
    zero_commit_projects: 0,
    failed_projects: 0,
    remote_projects: 0,
    remote_evidence_unverified_projects: 0,
  },
};
vm.runInContext("state.data = emptyFixture; state.selectedId = null; state.query = ''; renderQueue()", context);
assert.equal(elementFor("#empty-title").textContent, "No Git projects found");
assert.equal(elementFor("#clear-filters").hidden, true);
assert.equal(elementFor("#detail-placeholder").hidden, false);

console.log("frontend contract checks passed");
