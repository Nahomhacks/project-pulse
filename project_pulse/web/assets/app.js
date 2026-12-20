const $ = (selector, scope = document) => scope.querySelector(selector);
const $$ = (selector, scope = document) => [...scope.querySelectorAll(selector)];

const VALID_FILTERS = new Set(["all", "rescue", "dirty", "remote"]);
const VALID_SORTS = new Set(["risk", "changes", "name"]);
const VALID_DENSITIES = new Set(["comfortable", "compact"]);
const SEARCH_DEBOUNCE_MS = 150;
const CHANGED_PATH_PAGE_SIZE = 100;

const state = {
  data: null,
  selectedId: null,
  filter: readChoicePreference("pulse-filter", VALID_FILTERS, "all"),
  query: "",
  sort: readChoicePreference("pulse-sort", VALID_SORTS, "risk"),
  density: readChoicePreference("pulse-density", VALID_DENSITIES, "comfortable"),
  loading: false,
  refreshError: null,
  detailRepoId: null,
  changedPathPages: new Map(),
};

let searchDebounceTimer = null;
let scanClockTimer = null;

const elements = {
  root: $("#scan-root"),
  scanTime: $("#scan-time"),
  overviewTitle: $("#overview-title"),
  overviewNote: $("#overview-note"),
  coverageCard: $("#coverage-card"),
  coverageRing: $("#coverage-ring"),
  coverageValue: $("#coverage-value"),
  coverageLabel: $("#coverage-label"),
  metricRescue: $("#metric-rescue"),
  metricDirty: $("#metric-dirty"),
  metricRemote: $("#metric-remote"),
  metricRemoteNote: $("#metric-remote-note"),
  metricPayload: $("#metric-payload"),
  queueCount: $("#queue-count"),
  queueLoading: $("#queue-loading"),
  repoList: $("#repo-list"),
  emptyState: $("#empty-state"),
  emptyTitle: $("#empty-title"),
  emptyDescription: $("#empty-description"),
  clearFilters: $("#clear-filters"),
  errorState: $("#error-state"),
  errorMessage: $("#error-message"),
  warningSection: $("#scan-warnings"),
  warningCount: $("#scan-warning-count"),
  warningImpact: $("#scan-warnings-impact"),
  warningList: $("#scan-warning-list"),
  detailPanel: $("#detail-panel"),
  detailPlaceholder: $("#detail-placeholder"),
  detailContent: $("#detail-content"),
  refreshButton: $("#refresh-button"),
  searchInput: $("#search-input"),
  sortSelect: $("#sort-select"),
  liveStatus: $("#live-status"),
  scanDuration: $("#scan-duration"),
  exportToggle: $("#export-toggle"),
  exportMenu: $("#export-menu"),
  themeToggle: $("#theme-toggle"),
  toastRegion: $("#toast-region"),
};

function readPreference(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function readChoicePreference(key, allowed, fallback) {
  const value = readPreference(key);
  return allowed.has(value) ? value : fallback;
}

function writePreference(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Preferences are optional; the dashboard remains fully functional.
  }
}

function isRecord(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function validateScanPayload(payload) {
  const invalid = (message) => {
    throw new Error(`Invalid scan response: ${message}.`);
  };
  const require = (condition, message) => {
    if (!condition) invalid(message);
  };
  const finiteNonnegative = (value) => Number.isFinite(value) && value >= 0;
  const requireStrings = (values, message) => {
    require(Array.isArray(values) && values.every((value) => typeof value === "string"), message);
  };

  require(isRecord(payload), "the response is not an object");
  require(payload.version === 1, "the schema version is unsupported");
  require(typeof payload.root === "string", "root is missing");
  require(typeof payload.headline === "string", "headline is missing");
  require(
    typeof payload.scanned_at === "string" && !Number.isNaN(Date.parse(payload.scanned_at)),
    "scan timestamp is invalid",
  );
  require(finiteNonnegative(payload.duration_ms), "scan duration is invalid");
  require(typeof payload.discovery_truncated === "boolean", "discovery status is invalid");
  require(
    typeof payload.total_projects_is_lower_bound === "boolean",
    "project-count boundary status is invalid",
  );
  if ("discovery_incomplete" in payload) {
    require(typeof payload.discovery_incomplete === "boolean", "discovery completeness is invalid");
  }
  require(Array.isArray(payload.errors), "errors are missing");
  if ("discovery_warnings" in payload) {
    require(Array.isArray(payload.discovery_warnings), "discovery_warnings are invalid");
  }
  if ("evidence_warnings" in payload) {
    require(Array.isArray(payload.evidence_warnings), "evidence_warnings are invalid");
  }
  require(Array.isArray(payload.repositories), "repositories are missing");
  require(isRecord(payload.summary), "summary is missing");

  const summaryFields = [
    "total_projects",
    "analyzed_projects",
    "failed_projects",
    "unscanned_projects",
    "rescue_projects",
    "watch_projects",
    "unborn_projects",
    "dirty_projects",
    "remote_projects",
    "remote_evidence_unverified_projects",
    "protected_projects",
    "backup_coverage",
    "visible_untracked_bytes",
    "visible_changes",
    "local_only_commits",
  ];
  summaryFields.forEach((field) => {
    require(finiteNonnegative(payload.summary[field]), `summary.${field} is invalid`);
  });
  if ("zero_commit_projects" in payload.summary) {
    require(
      finiteNonnegative(payload.summary.zero_commit_projects),
      "summary.zero_commit_projects is invalid",
    );
  }
  require(payload.summary.backup_coverage <= 100, "summary.backup_coverage is invalid");

  const validateWarnings = (warnings, field) => {
    warnings.forEach((error, index) => {
      require(isRecord(error), `${field}[${index}] is invalid`);
      require(typeof error.path === "string", `${field}[${index}].path is invalid`);
      require(typeof error.message === "string", `${field}[${index}].message is invalid`);
    });
  };
  validateWarnings(payload.errors, "errors");
  validateWarnings(payload.discovery_warnings || [], "discovery_warnings");
  validateWarnings(payload.evidence_warnings || [], "evidence_warnings");

  const levels = new Set(["rescue", "high", "watch", "steady"]);
  payload.repositories.forEach((repo, index) => {
    const label = `repositories[${index}]`;
    require(isRecord(repo), `${label} is invalid`);
    ["id", "name", "path"].forEach((field) => {
      require(typeof repo[field] === "string", `${label}.${field} is invalid`);
    });
    require(levels.has(repo.attention_level), `${label}.attention_level is invalid`);
    require(
      finiteNonnegative(repo.attention_score) && repo.attention_score <= 100,
      `${label}.attention_score is invalid`,
    );
    require(finiteNonnegative(repo.untracked_bytes), `${label}.untracked_bytes is invalid`);

    require(isRecord(repo.status), `${label}.status is invalid`);
    require(finiteNonnegative(repo.status.total), `${label}.status.total is invalid`);
    require(typeof repo.status.truncated === "boolean", `${label}.status.truncated is invalid`);
    require(Array.isArray(repo.status.paths), `${label}.status.paths is invalid`);
    repo.status.paths.forEach((item, itemIndex) => {
      require(isRecord(item), `${label}.status.paths[${itemIndex}] is invalid`);
      require(typeof item.code === "string", `${label}.status.paths[${itemIndex}].code is invalid`);
      require(typeof item.path === "string", `${label}.status.paths[${itemIndex}].path is invalid`);
    });

    require(isRecord(repo.content), `${label}.content is invalid`);
    ["file_count", "total_bytes"].forEach((field) => {
      require(finiteNonnegative(repo.content[field]), `${label}.content.${field} is invalid`);
    });
    ["has_readme", "has_tests", "has_ci", "has_license", "has_gitignore"].forEach((field) => {
      require(typeof repo.content[field] === "boolean", `${label}.content.${field} is invalid`);
    });
    require(Array.isArray(repo.content.languages), `${label}.content.languages is invalid`);
    repo.content.languages.forEach((language, languageIndex) => {
      require(isRecord(language), `${label}.content.languages[${languageIndex}] is invalid`);
      require(typeof language.name === "string", `${label}.content.languages[${languageIndex}].name is invalid`);
      require(finiteNonnegative(language.files), `${label}.content.languages[${languageIndex}].files is invalid`);
    });

    require(isRecord(repo.git), `${label}.git is invalid`);
    require(typeof repo.git.branch === "string", `${label}.git.branch is invalid`);
    ["commit_count", "remote_count"].forEach((field) => {
      require(finiteNonnegative(repo.git[field]), `${label}.git.${field} is invalid`);
    });
    require(
      typeof repo.git.remote_evidence_verified === "boolean",
      `${label}.git.remote_evidence_verified is invalid`,
    );
    if ("remote_names" in repo.git) {
      requireStrings(repo.git.remote_names, `${label}.git.remote_names is invalid`);
    }
    if ("configured_remote_names" in repo.git) {
      requireStrings(
        repo.git.configured_remote_names,
        `${label}.git.configured_remote_names is invalid`,
      );
    }

    require(isRecord(repo.next_action), `${label}.next_action is invalid`);
    ["code", "title", "description"].forEach((field) => {
      require(typeof repo.next_action[field] === "string", `${label}.next_action.${field} is invalid`);
    });
    requireStrings(repo.next_action.commands, `${label}.next_action.commands is invalid`);
    if ("optional_steps" in repo.next_action) {
      require(Array.isArray(repo.next_action.optional_steps), `${label}.next_action.optional_steps is invalid`);
      repo.next_action.optional_steps.forEach((step, stepIndex) => {
        const stepLabel = `${label}.next_action.optional_steps[${stepIndex}]`;
        if (typeof step === "string") return;
        require(isRecord(step), `${stepLabel} is invalid`);
        if ("title" in step) require(typeof step.title === "string", `${stepLabel}.title is invalid`);
        if ("description" in step) {
          require(typeof step.description === "string", `${stepLabel}.description is invalid`);
        }
        if ("command" in step) require(typeof step.command === "string", `${stepLabel}.command is invalid`);
        if ("commands" in step) requireStrings(step.commands, `${stepLabel}.commands is invalid`);
        if ("caution" in step) {
          require(
            step.caution === null || typeof step.caution === "string",
            `${stepLabel}.caution is invalid`,
          );
        }
      });
    }
    require(
      repo.next_action.caution === null || typeof repo.next_action.caution === "string",
      `${label}.next_action.caution is invalid`,
    );

    require(Array.isArray(repo.factors), `${label}.factors is invalid`);
    repo.factors.forEach((factor, factorIndex) => {
      require(isRecord(factor), `${label}.factors[${factorIndex}] is invalid`);
      ["label", "detail", "severity"].forEach((field) => {
        require(typeof factor[field] === "string", `${label}.factors[${factorIndex}].${field} is invalid`);
      });
      require(finiteNonnegative(factor.weight), `${label}.factors[${factorIndex}].weight is invalid`);
    });
    requireStrings(repo.strengths, `${label}.strengths is invalid`);
  });

  return payload;
}

function scanWarningEntries(data) {
  const entries = [
    ...data.errors,
    ...(data.discovery_warnings || []),
    ...(data.evidence_warnings || []),
  ].map((error) => ({
    path: error.path,
    message: error.message,
  }));
  if (data.discovery_truncated) {
    entries.push({
      path: data.root,
      message: "The repository limit was reached; at least one additional project was not analyzed.",
    });
  } else if (data.discovery_incomplete && !(data.discovery_warnings || []).length) {
    entries.push({
      path: data.root,
      message: "At least one directory could not be enumerated, so repository discovery is incomplete.",
    });
  }
  return entries;
}

function escapeHTML(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function formatBytes(value) {
  let size = Math.max(0, Number(value) || 0);
  const units = ["B", "KB", "MB", "GB", "TB"];
  for (const unit of units) {
    if (size < 1000 || unit === units.at(-1)) {
      const digits = unit === "B" ? 0 : size >= 100 ? 0 : 1;
      return `${size.toFixed(digits)} ${unit}`;
    }
    size /= 1000;
  }
  return `${size.toFixed(1)} TB`;
}

function formatRelativeTime(iso) {
  if (!iso) return "Never committed";
  const date = new Date(iso);
  const delta = Math.max(0, Date.now() - date.getTime());
  const minutes = Math.floor(delta / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days}d ago`;
  const months = Math.floor(days / 30);
  if (months < 12) return `${months}mo ago`;
  return `${Math.floor(months / 12)}y ago`;
}

function renderScanAge() {
  if (!state.data) return;
  const prefix = state.refreshError ? "Last success" : "Scanned";
  const suffix = state.refreshError ? " · refresh failed" : "";
  elements.scanTime.textContent = `${prefix} ${formatRelativeTime(state.data.scanned_at)}${suffix}`;
}

function restartScanClock() {
  if (scanClockTimer) window.clearInterval(scanClockTimer);
  renderScanAge();
  scanClockTimer = window.setInterval(renderScanAge, 30_000);
}

function stopScanClock() {
  if (!scanClockTimer) return;
  window.clearInterval(scanClockTimer);
  scanClockTimer = null;
}

function compactNumber(value) {
  return new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 }).format(value || 0);
}

function remoteNames(repo) {
  if (!repo.git.remote_evidence_verified) return [];
  const configured = Array.isArray(repo.git.configured_remote_names)
    ? repo.git.configured_remote_names
    : Array.isArray(repo.git.remote_names)
      ? repo.git.remote_names
      : typeof repo.git.remote_name === "string"
        ? [repo.git.remote_name]
        : [];
  return [...new Set(configured.filter((name) => typeof name === "string" && name.trim()).map((name) => name.trim()))];
}

function remoteDisplay(repo) {
  if (!repo.git.remote_evidence_verified) return "unverified";
  const count = repo.git.remote_count;
  if (!count) return "none";
  const names = remoteNames(repo);
  if (!names.length) return `${count} linked`;
  const remaining = Math.max(0, count - names.length);
  return remaining ? `${names.join(", ")} +${remaining}` : names.join(", ");
}

function quoteCommandValue(value, windowsStyle) {
  const text = String(value);
  return windowsStyle
    ? `'${text.replaceAll("'", "''")}'`
    : `'${text.replaceAll("'", "'\"'\"'")}'`;
}

function fallbackOptionalCommands(repo) {
  if (!repo.git.remote_evidence_verified || repo.git.remote_count > 0) return [];
  const windowsStyle = /^[A-Za-z]:[\\/]/.test(repo.path);
  const prefix = `git -C ${quoteCommandValue(repo.path, windowsStyle)}`;
  const commands = [`${prefix} remote add origin '<REMOTE_URL>'`];
  if (!["detached HEAD", "unborn"].includes(repo.git.branch)) {
    commands.push(`${prefix} push -u -- origin ${quoteCommandValue(repo.git.branch, windowsStyle)}`);
  }
  return commands;
}

function optionalPlan(repo) {
  const hasExplicitSteps = Object.hasOwn(repo.next_action, "optional_steps");
  const rawSteps = Array.isArray(repo.next_action.optional_steps) ? repo.next_action.optional_steps : [];
  const commands = [];
  let title = "Optional remote step";
  let description = "Replace <REMOTE_URL>, then review each command before running it.";
  let caution = "Replace the quoted URL placeholder, verify destination visibility, and review history before running any remote command.";

  rawSteps.forEach((step) => {
    if (typeof step === "string") {
      commands.push(step);
      return;
    }
    if (!isRecord(step)) return;
    if (typeof step.title === "string" && step.title.trim()) title = step.title;
    if (typeof step.description === "string" && step.description.trim()) description = step.description;
    if (typeof step.caution === "string" && step.caution.trim()) caution = step.caution;
    if (typeof step.command === "string") commands.push(step.command);
    if (Array.isArray(step.commands)) commands.push(...step.commands.filter((command) => typeof command === "string"));
  });

  if (!commands.length && !hasExplicitSteps) commands.push(...fallbackOptionalCommands(repo));
  return { title, description, caution: commands.length ? caution : null, commands };
}

function statusLabel(level) {
  return {
    rescue: "RESCUE NOW",
    high: "HIGH ATTENTION",
    watch: "WATCH",
    steady: "STEADY",
  }[level] || "UNKNOWN";
}

function statusSymbol(level) {
  return level === "rescue" ? "!" : level === "high" ? "↑" : level === "watch" ? "·" : "✓";
}

function setLoading(loading) {
  state.loading = loading;
  elements.refreshButton.disabled = loading;
  elements.refreshButton.classList.toggle("is-spinning", loading);
  elements.queueLoading.hidden = !loading || Boolean(state.data);
  if (loading) elements.liveStatus.textContent = "Scanning local Git projects.";
}

function setDataControlsEnabled(enabled) {
  const controls = [
    elements.searchInput,
    elements.sortSelect,
    elements.exportToggle,
    ...$$('[data-filter]'),
    ...$$('[data-metric-filter]'),
    ...$$('[data-density]'),
  ];
  controls.forEach((control) => {
    control.disabled = !enabled;
  });
}

async function loadScan({ force = false } = {}) {
  const previousData = state.data;
  const previousSelectedId = state.selectedId;
  const previousDetailRepoId = state.detailRepoId;
  setLoading(true);
  elements.errorState.hidden = true;
  try {
    const response = await fetch(`/api/scan?refresh=${force ? "1" : "0"}`, {
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok) throw new Error(payload?.error || `Local scanner returned ${response.status}.`);
    validateScanPayload(payload);
    state.data = payload;
    state.refreshError = null;
    state.changedPathPages.clear();
    setDataControlsEnabled(true);
    const selectedStillExists = payload.repositories.some((repo) => repo.id === state.selectedId);
    if (!selectedStillExists) state.selectedId = payload.repositories[0]?.id || null;
    renderAll();
    restartScanClock();
    const count = payload.summary.total_projects;
    const warningCount = scanWarningEntries(payload).length;
    elements.liveStatus.textContent = `Scan complete. ${count} project${count === 1 ? "" : "s"} found${warningCount ? ` with ${warningCount} warning${warningCount === 1 ? "" : "s"}` : ""}.`;
    if (force) showToast(`Scan refreshed · ${count} project${count === 1 ? "" : "s"} checked`);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    state.data = previousData;
    state.selectedId = previousSelectedId;
    state.detailRepoId = previousDetailRepoId;
    if (previousData) {
      state.refreshError = message;
      setDataControlsEnabled(true);
      renderAll();
      restartScanClock();
      showToast("Refresh failed · showing the last successful scan");
      elements.liveStatus.textContent = `Refresh failed. The last successful scan remains visible. ${message}`;
    } else {
      renderError(message);
    }
  } finally {
    setLoading(false);
  }
}

function renderAll() {
  if (!state.data) return;
  renderOverview();
  renderWarnings();
  renderQueue();
}

function renderWarnings() {
  const entries = scanWarningEntries(state.data);
  elements.warningSection.hidden = entries.length === 0;
  elements.warningList.replaceChildren();
  if (!entries.length) return;

  elements.warningCount.textContent = `${entries.length} WARNING${entries.length === 1 ? "" : "S"}`;
  if (state.data.discovery_truncated || state.data.discovery_incomplete) {
    elements.warningImpact.textContent = "Coverage is forced to 0% because repository discovery is incomplete.";
  } else if (state.data.summary.failed_projects > 0) {
    elements.warningImpact.textContent = `${state.data.summary.failed_projects} discovered project${state.data.summary.failed_projects === 1 ? " remains" : "s remain"} uncovered until Git evidence can be verified.`;
  } else {
    elements.warningImpact.textContent = "Affected project evidence stays uncovered until local Git state can be verified.";
  }

  entries.forEach((entry) => {
    const item = document.createElement("li");
    const path = document.createElement("strong");
    const message = document.createElement("span");
    path.textContent = entry.path;
    message.textContent = entry.message;
    item.append(path, message);
    elements.warningList.append(item);
  });
}

function renderOverview() {
  const { summary, headline, root, duration_ms: durationMs } = state.data;
  elements.root.textContent = root;
  elements.root.title = root;
  renderScanAge();
  elements.overviewTitle.textContent = headline;

  if (state.data.discovery_truncated) {
    elements.overviewNote.textContent = "The repository limit was reached and at least one additional project was not analyzed. Increase --max-repos for complete local coverage evidence.";
  } else if (state.data.discovery_incomplete) {
    elements.overviewNote.textContent = "At least one workspace location could not be inspected. Review the warning details; coverage remains at zero until discovery is complete.";
  } else if (summary.failed_projects > 0) {
    elements.overviewNote.textContent = `${summary.failed_projects} discovered project${summary.failed_projects === 1 ? "" : "s"} could not be safely scored. The Scan warnings panel lists each failure; no failed project counts as covered.`;
  } else if (summary.unborn_projects > 0) {
    elements.overviewNote.textContent =
      "These worktrees contain real files but no commit yet. Start with the ranked review sequence; Project Pulse will never run it for you.";
  } else if (summary.visible_changes > 0) {
    elements.overviewNote.textContent =
      "Your history exists. The queue now prioritizes local-only changes, missing remotes, and cooling momentum.";
  } else if (summary.total_projects === 0) {
    elements.overviewNote.textContent =
      "No repository markers were found inside this boundary. Restart with a wider --root or --max-depth when needed.";
  } else {
    elements.overviewNote.textContent =
      "The scanned projects are locally stable. The queue still shows documentation, automation, and momentum signals worth strengthening.";
  }

  const coverage = summary.backup_coverage;
  elements.coverageRing.style.setProperty("--coverage", `${coverage * 3.6}deg`);
  elements.coverageValue.textContent = `${coverage}%`;
  elements.coverageLabel.textContent =
    summary.total_projects === 0
      ? "No projects in range"
      : coverage >= 80
        ? "Safety loop strong"
        : coverage >= 40
          ? "Coverage forming"
          : "Coverage exposed";
  elements.coverageCard.setAttribute(
    "aria-label",
    `${coverage} percent local backup coverage: ${summary.protected_projects} of ${summary.total_projects} projects have committed history, a configured upstream, and no detected dirty, ahead, local-only, or stashed work. Remote availability was not contacted.`,
  );

  const zeroCommitProjects = Number.isFinite(summary.zero_commit_projects)
    ? summary.zero_commit_projects
    : state.data.repositories.filter((repo) => repo.git.commit_count === 0).length;
  elements.metricRescue.textContent = zeroCommitProjects;
  elements.metricDirty.textContent = summary.dirty_projects;
  const remoteUnknown =
    summary.remote_evidence_unverified_projects + summary.failed_projects + summary.unscanned_projects;
  const remoteEvidenceTotal = Math.max(0, summary.total_projects - remoteUnknown);
  elements.metricRemote.textContent = `${summary.remote_projects}/${remoteUnknown ? remoteEvidenceTotal : summary.total_projects}${state.data.total_projects_is_lower_bound ? "+" : ""}`;
  elements.metricRemoteNote.textContent = remoteUnknown
    ? `${remoteUnknown} remote check${remoteUnknown === 1 ? "" : "s"} unverified`
    : "configured destinations";
  elements.metricRemote.closest(".metric").title = remoteUnknown
    ? `${summary.remote_projects} project${summary.remote_projects === 1 ? "" : "s"} with a verified configured remote; ${remoteUnknown} unverified.`
    : "Projects with at least one locally configured remote destination.";
  elements.metricPayload.textContent = formatBytes(summary.visible_untracked_bytes);
  elements.metricRescue.closest(".metric").classList.toggle("has-value", zeroCommitProjects > 0);
  const warningCount = scanWarningEntries(state.data).length;
  elements.scanDuration.textContent = `${durationMs} ms scan${warningCount ? ` · ${warningCount} warning${warningCount === 1 ? "" : "s"}` : ""}`;
}

function filteredRepos() {
  if (!state.data) return [];
  const query = state.query.trim().toLocaleLowerCase();
  const repos = state.data.repositories.filter((repo) => {
    const matchesFilter =
      state.filter === "all" ||
      (state.filter === "rescue" && repo.git.commit_count === 0) ||
      (state.filter === "dirty" && repo.status.total > 0) ||
      (state.filter === "remote" && repo.git.remote_evidence_verified && repo.git.remote_count > 0);
    if (!matchesFilter) return false;
    if (!query) return true;
    const haystack = [repo.name, repo.path].join(" ").toLocaleLowerCase();
    return haystack.includes(query);
  });

  return repos.sort((a, b) => {
    if (state.sort === "name") return a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
    if (state.sort === "changes") return b.status.total - a.status.total || b.attention_score - a.attention_score;
    return b.attention_score - a.attention_score || b.status.total - a.status.total;
  });
}

function repoCard(repo) {
  const selected = repo.id === state.selectedId;
  const firstLanguage = repo.content.languages[0]?.name;
  const remoteChip = !repo.git.remote_evidence_verified
    ? `<span class="micro-chip alert">? remote unverified</span>`
    : repo.git.remote_count
      ? `<span class="micro-chip" title="${escapeHTML(remoteDisplay(repo))}">↗ ${repo.git.remote_count} remote${repo.git.remote_count === 1 ? "" : "s"}</span>`
      : `<span class="micro-chip alert">○ no remote</span>`;
  const changeChip = repo.status.total
    ? `<span class="micro-chip alert">△ ${repo.status.total} change${repo.status.total === 1 ? "" : "s"}</span>`
    : `<span class="micro-chip">✓ clean</span>`;
  const languageChip = firstLanguage ? `<span class="micro-chip">${escapeHTML(firstLanguage)}</span>` : "";

  return `
    <button
      class="repo-card${selected ? " selected" : ""}"
      type="button"
      aria-pressed="${selected}"
      data-repo-id="${escapeHTML(repo.id)}"
    >
      <span class="risk-box ${escapeHTML(repo.attention_level)}">
        <strong>${repo.attention_score}</strong><small>RISK</small>
      </span>
      <span class="repo-identity">
        <span class="repo-name">${escapeHTML(repo.name)}</span>
        <span class="repo-subline">${escapeHTML(repo.git.branch)} · ${repo.content.file_count} files · ${formatBytes(repo.content.total_bytes)}</span>
        <span class="repo-meta">${changeChip}${remoteChip}${languageChip}</span>
      </span>
      <span class="repo-action">
        <small>NEXT MOVE</small>
        <strong>${escapeHTML(repo.next_action.title)}</strong>
        <span class="repo-action-code">${escapeHTML(repo.next_action.code.replaceAll("_", " "))}</span>
      </span>
      <span class="repo-arrow" aria-hidden="true">›</span>
    </button>`;
}

function renderQueue() {
  if (!state.data) {
    elements.repoList.innerHTML = "";
    elements.emptyState.hidden = true;
    return;
  }
  const repos = filteredRepos();
  if (!repos.some((repo) => repo.id === state.selectedId)) {
    state.selectedId = repos[0]?.id || null;
  }
  elements.repoList.classList.toggle("compact", state.density === "compact");
  elements.repoList.innerHTML = repos.map(repoCard).join("");
  const failedSuffix = state.data.summary.failed_projects
    ? ` · ${state.data.summary.failed_projects} unverified`
    : "";
  const partialSuffix = state.data.discovery_truncated
    ? " · more projects unscanned"
    : state.data.discovery_incomplete
      ? " · discovery incomplete"
      : "";
  elements.queueCount.textContent = `${repos.length} of ${state.data.repositories.length} analyzed project${state.data.repositories.length === 1 ? "" : "s"} shown${failedSuffix}${partialSuffix}`;
  elements.emptyState.hidden = repos.length > 0;
  if (!repos.length) {
    if (state.data.summary.total_projects === 0) {
      elements.emptyTitle.textContent = "No Git projects found";
      elements.emptyDescription.textContent = "No repository markers were found inside this boundary. Restart with a wider --root or --max-depth when needed.";
      elements.clearFilters.hidden = true;
    } else if (state.data.repositories.length === 0) {
      elements.emptyTitle.textContent = "No verified projects to show";
      elements.emptyDescription.textContent = "Project discovery found incomplete or unreadable evidence. Review the scan warnings before widening the boundary.";
      elements.clearFilters.hidden = true;
    } else {
      elements.emptyTitle.textContent = "No projects match this view";
      elements.emptyDescription.textContent = "Clear the search or choose another filter. The scan boundary is shown at the top.";
      elements.clearFilters.hidden = false;
    }
  }
  elements.queueLoading.hidden = true;
  elements.errorState.hidden = true;
  renderDetails(getSelectedRepo(), {
    position: repos.findIndex((repo) => repo.id === state.selectedId) + 1,
  });
}

function getSelectedRepo() {
  return state.data?.repositories.find((repo) => repo.id === state.selectedId) || null;
}

function renderDetails(repo, { position = 0 } = {}) {
  const changedWasOpen = Boolean(repo && state.detailRepoId === repo.id && $("#changed-details").open);
  const optionalWasOpen = Boolean(
    repo &&
      state.detailRepoId === repo.id &&
      !$("#optional-commands-panel").hidden,
  );
  if (!repo) {
    state.detailRepoId = null;
    elements.detailPlaceholder.hidden = false;
    elements.detailContent.hidden = true;
    return;
  }
  elements.detailPlaceholder.hidden = true;
  elements.detailContent.hidden = false;
  state.detailRepoId = repo.id;
  const status = $("#detail-status");
  status.className = `status-chip status-${repo.attention_level}`;
  status.textContent = statusLabel(repo.attention_level);
  $("#detail-position").textContent = `PRIORITY ${String(Math.max(1, position)).padStart(2, "0")}`;
  $("#detail-title").textContent = repo.name;
  $("#detail-path").textContent = repo.path;
  $("#detail-path").title = repo.path;
  $("#path-copy").setAttribute("aria-label", `Copy project path: ${repo.path}`);
  $("#detail-score").textContent = repo.attention_score;
  const scoreDial = $("#score-dial");
  scoreDial.style.setProperty("--score", `${repo.attention_score * 3.6}deg`);
  scoreDial.setAttribute("aria-label", `${repo.attention_score} out of 100 attention score.`);
  $("#detail-branch").textContent = repo.git.branch;
  $("#detail-commits").textContent = compactNumber(repo.git.commit_count);
  $("#detail-changes").textContent = compactNumber(repo.status.total);
  const detailRemote = $("#detail-remote");
  detailRemote.textContent = remoteDisplay(repo);
  detailRemote.title = repo.git.remote_evidence_verified
    ? remoteNames(repo).join(", ")
    : "Git could not verify configured remote evidence.";
  $("#next-title").textContent = repo.next_action.title;
  $("#next-description").textContent = repo.next_action.description;
  renderCommands(repo);
  renderOptionalCommands(repo, { expanded: optionalWasOpen });
  renderFactors(repo);
  renderInventory(repo, { changedWasOpen });
}

function renderCommands(repo) {
  const section = $("#commands-section");
  const list = $("#command-list");
  const commands = repo.next_action.commands;
  section.hidden = commands.length === 0;
  list.innerHTML = commands
    .map(
      (command, index) => `
        <li>
          <code>${escapeHTML(command)}</code>
          <button type="button" data-copy-command="${index}" aria-label="Copy command ${index + 1}">⧉</button>
        </li>`,
    )
    .join("");
  const caution = $("#command-caution");
  caution.hidden = !repo.next_action.caution;
  caution.textContent = repo.next_action.caution || "";
}

function renderOptionalCommands(repo, { expanded = false } = {}) {
  const plan = optionalPlan(repo);
  const toggle = $("#optional-toggle");
  const panel = $("#optional-commands-panel");
  const available = plan.commands.length > 0;
  toggle.hidden = !available;
  panel.hidden = !available || !expanded;
  toggle.setAttribute("aria-expanded", String(available && expanded));
  toggle.setAttribute(
    "aria-label",
    `${expanded ? "Hide" : "Show"} optional remote commands`,
  );
  toggle.title = `${expanded ? "Hide" : "Show"} optional remote commands`;
  $("#optional-title").textContent = plan.title;
  $("#optional-description").textContent = plan.description;
  $("#optional-command-list").innerHTML = plan.commands
    .map(
      (command, index) => `
        <li>
          <code>${escapeHTML(command)}</code>
          <button type="button" data-copy-optional="${index}" aria-label="Copy optional command ${index + 1}">⧉</button>
        </li>`,
    )
    .join("");
  const caution = $("#optional-caution");
  caution.hidden = !available || !plan.caution;
  caution.textContent = plan.caution || "";
}

function renderFactors(repo) {
  const list = $("#factor-list");
  if (!repo.factors.length) {
    const strengths = repo.strengths.length ? ` ${repo.strengths.join(" · ")}.` : "";
    list.innerHTML = `<div class="strength-only">No active risk factor was scored.${escapeHTML(strengths)}</div>`;
    return;
  }
  list.innerHTML = repo.factors
    .map(
      (factor) => `
        <div class="factor ${escapeHTML(factor.severity)}">
          <span class="factor-icon" aria-hidden="true">${statusSymbol(factor.severity === "critical" ? "rescue" : "high")}</span>
          <span class="factor-copy">
            <strong>${escapeHTML(factor.label)}</strong>
            <p>${escapeHTML(factor.detail)}</p>
          </span>
          <span class="factor-weight">+${factor.weight}</span>
        </div>`,
    )
    .join("");
}

function renderInventory(repo, { changedWasOpen = false } = {}) {
  $("#inventory-size").textContent = `${repo.content.file_count} files · ${formatBytes(repo.content.total_bytes)}`;
  const signals = [
    ["README", repo.content.has_readme],
    ["TESTS", repo.content.has_tests],
    ["CI", repo.content.has_ci],
    ["LICENSE", repo.content.has_license],
    ["GITIGNORE", repo.content.has_gitignore],
  ];
  $("#signal-row").innerHTML = signals
    .map(([label, active]) => `<span class="signal${active ? " on" : ""}">${active ? "✓" : "○"} ${label}</span>`)
    .join("");
  $("#language-row").innerHTML = repo.content.languages.length
    ? repo.content.languages
        .map((item) => `<span class="signal">${escapeHTML(item.name)} · ${item.files}</span>`)
        .join("")
    : `<span class="signal">No recognized file types</span>`;

  const changedDetails = $("#changed-details");
  const changedPaths = repo.status.paths;
  changedDetails.hidden = changedPaths.length === 0;
  changedDetails.open = changedPaths.length > 0 && changedWasOpen;
  const pageCount = Math.max(1, Math.ceil(changedPaths.length / CHANGED_PATH_PAGE_SIZE));
  const requestedPage = state.changedPathPages.get(repo.id) || 0;
  const page = Math.min(Math.max(0, requestedPage), pageCount - 1);
  state.changedPathPages.set(repo.id, page);
  const start = page * CHANGED_PATH_PAGE_SIZE;
  const end = Math.min(start + CHANGED_PATH_PAGE_SIZE, changedPaths.length);
  const totalLabel = `${changedPaths.length}${repo.status.truncated ? "+" : ""}`;
  $("#changed-count").textContent = changedPaths.length > CHANGED_PATH_PAGE_SIZE || repo.status.truncated
    ? `Paths ${start + 1}–${end} of ${totalLabel}`
    : `${changedPaths.length} paths`;
  $("#changed-list").innerHTML = changedPaths
    .slice(start, end)
    .map((item) => `<li><b>${escapeHTML(item.code)}</b> ${escapeHTML(item.path)}</li>`)
    .join("");
  const pagination = $("#changed-pagination");
  pagination.hidden = changedPaths.length <= CHANGED_PATH_PAGE_SIZE;
  $("#changed-previous").disabled = page === 0;
  $("#changed-next").disabled = page >= pageCount - 1;
  $("#changed-page-status").textContent = `Page ${page + 1} of ${pageCount}`;
}

function renderError(message) {
  state.data = null;
  state.selectedId = null;
  state.refreshError = null;
  state.detailRepoId = null;
  setDataControlsEnabled(false);
  elements.queueLoading.hidden = true;
  elements.repoList.innerHTML = "";
  elements.emptyState.hidden = true;
  elements.errorState.hidden = false;
  elements.warningSection.hidden = true;
  elements.warningList.replaceChildren();
  elements.errorMessage.textContent = `${message} Make sure the local Project Pulse server is still running.`;
  elements.scanTime.textContent = "No successful scan";
  elements.overviewTitle.textContent = "The local scanner is unavailable.";
  elements.overviewNote.textContent = "Restart Project Pulse, then retry. No repository action was attempted.";
  elements.liveStatus.textContent = `Scan failed: ${message}`;
  stopScanClock();
  renderDetails(null);
}

function selectRepo(id, { focusDetail = false } = {}) {
  if (!state.data?.repositories.some((repo) => repo.id === id)) return;
  state.selectedId = id;
  renderQueue();
  if (focusDetail && window.matchMedia("(max-width: 920px)").matches) {
    elements.detailPanel.scrollIntoView({ behavior: scrollBehavior(), block: "start" });
    $("#detail-title").focus({ preventScroll: true });
  } else {
    elements.repoList.querySelector(`[data-repo-id="${CSS.escape(id)}"]`)?.focus({ preventScroll: true });
  }
}

function syncFilterControls() {
  $$("[data-filter]").forEach((button) => {
    const active = button.dataset.filter === state.filter;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
}

function setFilter(filter, { persist = true } = {}) {
  if (searchDebounceTimer) {
    window.clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
  state.filter = VALID_FILTERS.has(filter) ? filter : "all";
  if (persist) writePreference("pulse-filter", state.filter);
  syncFilterControls();
  renderQueue();
}

async function copyText(text, successMessage = "Copied") {
  try {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      textarea.setAttribute("readonly", "");
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.append(textarea);
      textarea.select();
      const copied = document.execCommand("copy");
      textarea.remove();
      if (!copied) throw new Error("Clipboard unavailable");
    }
    showToast(successMessage);
  } catch {
    showToast("Clipboard unavailable · select and copy the text manually");
  }
}

function showToast(message) {
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.textContent = message;
  elements.toastRegion.append(toast);
  window.setTimeout(() => toast.remove(), 2800);
}

function scrollBehavior() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
}

function closeExportMenu() {
  const restoreFocus = !elements.exportMenu.hidden && elements.exportMenu.contains(document.activeElement);
  elements.exportMenu.hidden = true;
  elements.exportToggle.setAttribute("aria-expanded", "false");
  if (restoreFocus) elements.exportToggle.focus();
}

function visibleExportPayload() {
  const projects = filteredRepos().map((repo) => {
    const optional = optionalPlan(repo);
    return {
      name: repo.name,
      absolute_path: repo.path,
      risk_score: repo.attention_score,
      branch: repo.git.branch,
      commit_count: repo.git.commit_count,
      changed_file_count: repo.status.total,
      configured_remotes: {
        verified: repo.git.remote_evidence_verified,
        count: repo.git.remote_evidence_verified ? repo.git.remote_count : null,
        names: remoteNames(repo),
      },
      untracked_payload_size: {
        bytes: repo.untracked_bytes,
        display: formatBytes(repo.untracked_bytes),
      },
      recommended_next_move: {
        title: repo.next_action.title,
        description: repo.next_action.description,
        caution: repo.next_action.caution,
        commands: [...repo.next_action.commands],
        optional_commands: [...optional.commands],
        optional_caution: optional.caution,
      },
    };
  });
  return {
    report: "Project Pulse visible project export",
    scope: "Currently visible/filtered project set at export time.",
    exported_at: new Date().toISOString(),
    scan: {
      root: state.data.root,
      scanned_at: state.data.scanned_at,
      filter: state.filter,
      search: state.query.trim(),
      sort: state.sort,
      visible_projects: projects.length,
      analyzed_projects: state.data.repositories.length,
    },
    projects,
  };
}

function exportReport(format) {
  closeExportMenu();
  if (!state.data || format !== "json") return;
  try {
    if (searchDebounceTimer) {
      window.clearTimeout(searchDebounceTimer);
      searchDebounceTimer = null;
      renderQueue();
    }
    const report = visibleExportPayload();
    const payload = JSON.stringify(report, null, 2) + "\n";
    const blob = new Blob([payload], { type: "application/json;charset=utf-8" });
    const stamp = new Date().toISOString().slice(0, 10);
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `project-pulse-visible-${stamp}.json`;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
    showToast(`JSON visible set downloaded · ${report.projects.length} project${report.projects.length === 1 ? "" : "s"}`);
  } catch (error) {
    showToast(`Export failed · ${error instanceof Error ? error.message : error}`);
  }
}

function preferredTheme() {
  const stored = readPreference("pulse-theme");
  if (stored === "light" || stored === "dark") return stored;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  document.documentElement.style.colorScheme = theme;
  elements.themeToggle.setAttribute("aria-label", `Use ${theme === "dark" ? "light" : "dark"} theme`);
  elements.themeToggle.title = `Use ${theme === "dark" ? "light" : "dark"} theme`;
}

elements.refreshButton.addEventListener("click", () => loadScan({ force: true }));
$("#retry-button").addEventListener("click", () => loadScan({ force: true }));
$("#clear-filters").addEventListener("click", () => {
  elements.searchInput.value = "";
  state.query = "";
  setFilter("all");
});

elements.repoList.addEventListener("click", (event) => {
  const card = event.target.closest("[data-repo-id]");
  if (card) selectRepo(card.dataset.repoId, { focusDetail: true });
});

elements.searchInput.addEventListener("input", (event) => {
  state.query = event.target.value;
  if (searchDebounceTimer) window.clearTimeout(searchDebounceTimer);
  searchDebounceTimer = window.setTimeout(() => {
    searchDebounceTimer = null;
    renderQueue();
  }, SEARCH_DEBOUNCE_MS);
});

elements.sortSelect.addEventListener("change", (event) => {
  if (searchDebounceTimer) {
    window.clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
  state.sort = VALID_SORTS.has(event.target.value) ? event.target.value : "risk";
  elements.sortSelect.value = state.sort;
  writePreference("pulse-sort", state.sort);
  renderQueue();
});

$$('[data-filter]').forEach((button) => button.addEventListener("click", () => setFilter(button.dataset.filter)));

$$('[data-metric-filter]').forEach((button) =>
  button.addEventListener("click", () => {
    const metric = button.dataset.metricFilter;
    if (metric === "remote") setFilter("remote");
    else if (metric === "dirty") setFilter("dirty");
    else setFilter("rescue");
    elements.repoList.scrollIntoView({ behavior: scrollBehavior(), block: "nearest" });
  }),
);

$$('[data-density]').forEach((button) =>
  button.addEventListener("click", () => {
    if (searchDebounceTimer) {
      window.clearTimeout(searchDebounceTimer);
      searchDebounceTimer = null;
    }
    state.density = button.dataset.density;
    writePreference("pulse-density", state.density);
    $$('[data-density]').forEach((item) => {
      const active = item.dataset.density === state.density;
      item.classList.toggle("active", active);
      item.setAttribute("aria-pressed", String(active));
    });
    renderQueue();
  }),
);

$("#command-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-copy-command]");
  const repo = getSelectedRepo();
  if (!button || !repo) return;
  const command = repo.next_action.commands[Number(button.dataset.copyCommand)];
  if (command) copyText(command, "Command copied — review before running");
});

$("#copy-plan").addEventListener("click", () => {
  const repo = getSelectedRepo();
  if (!repo) return;
  copyText(repo.next_action.commands.join("\n"), "Command sequence copied — review before running");
});

$("#optional-toggle").addEventListener("click", () => {
  const panel = $("#optional-commands-panel");
  const opening = panel.hidden;
  panel.hidden = !opening;
  const toggle = $("#optional-toggle");
  toggle.setAttribute("aria-expanded", String(opening));
  toggle.setAttribute("aria-label", `${opening ? "Hide" : "Show"} optional remote commands`);
  toggle.title = `${opening ? "Hide" : "Show"} optional remote commands`;
});

$("#optional-command-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-copy-optional]");
  const repo = getSelectedRepo();
  if (!button || !repo) return;
  const command = optionalPlan(repo).commands[Number(button.dataset.copyOptional)];
  if (command) copyText(command, "Optional command copied — customize and review it first");
});

$("#copy-optional-plan").addEventListener("click", () => {
  const repo = getSelectedRepo();
  if (!repo) return;
  const commands = optionalPlan(repo).commands;
  if (commands.length) {
    copyText(commands.join("\n"), "Optional commands copied — customize and review them first");
  }
});

$("#path-copy").addEventListener("click", () => {
  const repo = getSelectedRepo();
  if (repo) copyText(repo.path, "Project path copied");
});

function moveChangedPathPage(delta) {
  const repo = getSelectedRepo();
  if (!repo) return;
  const pageCount = Math.max(1, Math.ceil(repo.status.paths.length / CHANGED_PATH_PAGE_SIZE));
  const current = state.changedPathPages.get(repo.id) || 0;
  const next = Math.min(Math.max(0, current + delta), pageCount - 1);
  if (next === current) return;
  state.changedPathPages.set(repo.id, next);
  renderInventory(repo, { changedWasOpen: true });
  elements.liveStatus.textContent = `Visible working set page ${next + 1} of ${pageCount}.`;
}

$("#changed-previous").addEventListener("click", () => moveChangedPathPage(-1));
$("#changed-next").addEventListener("click", () => moveChangedPathPage(1));

elements.exportToggle.addEventListener("click", () => {
  const open = elements.exportMenu.hidden;
  elements.exportMenu.hidden = !open;
  elements.exportToggle.setAttribute("aria-expanded", String(open));
});

elements.exportMenu.addEventListener("click", (event) => {
  const button = event.target.closest("[data-export]");
  if (button) exportReport(button.dataset.export);
});

document.addEventListener("click", (event) => {
  if (!event.target.closest(".export-menu")) closeExportMenu();
});

elements.themeToggle.addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(next);
  writePreference("pulse-theme", next);
});

document.addEventListener("keydown", (event) => {
  const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName);
  if (event.key === "/" && !typing) {
    event.preventDefault();
    elements.searchInput.focus();
  }
  if (event.key === "Escape") {
    closeExportMenu();
    if (document.activeElement === elements.searchInput) {
      event.preventDefault();
      if (searchDebounceTimer) {
        window.clearTimeout(searchDebounceTimer);
        searchDebounceTimer = null;
      }
      elements.searchInput.value = "";
      state.query = "";
      renderQueue();
      elements.searchInput.blur();
    }
  }
});

applyTheme(preferredTheme());
setDataControlsEnabled(false);
elements.sortSelect.value = state.sort;
syncFilterControls();
$$('[data-density]').forEach((button) => {
  const active = button.dataset.density === state.density;
  button.classList.toggle("active", active);
  button.setAttribute("aria-pressed", String(active));
});
window.addEventListener("pagehide", stopScanClock);
window.addEventListener("pageshow", () => {
  if (state.data) restartScanClock();
});
loadScan();
