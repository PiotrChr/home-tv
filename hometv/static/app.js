const state = {
  user: null,
  authMode: "login",
  view: "dashboard",
  kind: "all",
  query: "",
  filters: {},
  media: [],
  albums: [],
  series: [],
  listSort: {
    all: "title_asc",
    movie: "title_asc",
    music: "artist_asc",
    tv: "title_asc",
    series: "title_asc",
  },
  pagedList: {
    key: "",
    mode: "",
    loading: false,
    done: true,
    offset: 0,
    total: 0,
    limit: 60,
    token: 0,
  },
  lists: [],
  listMemberships: new Map(),
  activeListId: null,
  activeSeriesTitle: null,
  friends: [],
  peopleQuery: "",
  profileUserId: null,
  recommendFriendQuery: "",
  recommendSelections: new Set(),
  notifications: [],
  unreadNotifications: 0,
  notificationPoll: null,
  searchResults: { local: [], remote: [] },
  searchToken: 0,
  searchActiveIndex: -1,
  sidebarCounts: {},
  settings: null,
  apiTokens: [],
  apiTokenCreated: null,
  aiRecommendation: {
    listId: null,
    mediaKind: "movie",
    item: null,
    excludeIds: [],
  },
  aiList: {
    mediaKind: "music",
    temporary: true,
    draft: null,
  },
  movieRequests: [],
  libraryScanJobId: null,
  metadataCleanupJobId: null,
  metadataCleanupLog: [],
  metadataCleanupResult: null,
  metadataCleanupError: "",
  metadataCleanupLogSignature: "",
  metadataCleanupQueue: {
    items: [],
    running: false,
    active: null,
    sequence: 0,
  },
  currentPlayback: null,
  selected: null,
  selectedAudioTrackIndex: 0,
  playbackMode: "direct",
  pendingListItem: null,
  pendingRecommendation: null,
  loadingTasks: [],
  selectedProgress: null,
  hls: null,
  lastProgressSentAt: 0,
  playbackStarted: false,
  playerOpen: false,
  playerMinimized: false,
  closingPlayer: false,
  startFreshPlayback: false,
  seekingPlayback: false,
  fullscreenControlsTimer: null,
  playerStageHover: false,
  playerStageClickTimer: null,
  selectedSubtitleId: null,
  musicQueueSearchQuery: "",
  musicQueueSearchResults: [],
  musicQueueSearchStatus: "",
  musicQueueSearchToken: 0,
  musicQueue: {
    items: [],
    originalItems: [],
    index: -1,
    shuffle: false,
    source: "",
  },
  playbackQueue: {
    items: [],
    index: -1,
    source: "",
  },
};

const el = (id) => document.getElementById(id);
const LIST_PAGE_SIZE = 60;
const LIST_SORT_OPTIONS = {
  media: [
    ["title_asc", "Title A-Z"],
    ["title_desc", "Title Z-A"],
    ["newest", "Recently added"],
    ["oldest", "Oldest added"],
    ["year_desc", "Newest year"],
    ["year_asc", "Oldest year"],
    ["rating_desc", "Top rated"],
  ],
  albums: [
    ["artist_asc", "Artist A-Z"],
    ["title_asc", "Album A-Z"],
    ["title_desc", "Album Z-A"],
    ["newest", "Recently added"],
    ["oldest", "Oldest added"],
    ["year_desc", "Newest year"],
    ["year_asc", "Oldest year"],
  ],
  series: [
    ["title_asc", "Title A-Z"],
    ["title_desc", "Title Z-A"],
    ["newest", "Recently added"],
    ["oldest", "Oldest added"],
    ["year_desc", "Newest year"],
    ["year_asc", "Oldest year"],
    ["episodes_desc", "Most episodes"],
    ["rating_desc", "Top rated"],
  ],
};
let activeTooltipTarget = null;
let tooltipShowTimer = null;
let listObserver = null;
const debouncedMusicQueueSearch = debounce(searchMusicQueueTracks, 240);

async function api(path, options = {}) {
  const response = await fetch(path, {
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!response.ok) {
    let detail = response.statusText;
    let rawDetail = null;
    try {
      const payload = await response.json();
      rawDetail = payload.detail ?? null;
      detail = formatApiDetail(rawDetail || detail);
    } catch (_) {
      // Ignore non-JSON error bodies.
    }
    const error = new Error(detail);
    error.status = response.status;
    error.detail = rawDetail;
    throw error;
  }
  return response.json();
}

function formatApiDetail(detail) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map(formatValidationIssue).filter(Boolean).join("; ") || "Request failed";
  }
  if (detail && typeof detail === "object") {
    for (const key of ["message", "msg", "detail", "error"]) {
      if (typeof detail[key] === "string") return detail[key];
    }
    const values = Object.values(detail).filter((value) => typeof value === "string");
    if (values.length) return values.join("; ");
  }
  return "Request failed";
}

function formatValidationIssue(issue) {
  if (!issue || typeof issue !== "object") return String(issue || "");
  const loc = Array.isArray(issue.loc) ? issue.loc.filter((part) => part !== "body") : [];
  const field = loc.length ? String(loc[loc.length - 1]).replace(/_/g, " ") : "";
  const label = field ? `${field.charAt(0).toUpperCase()}${field.slice(1)}: ` : "";
  return `${label}${issue.msg || "Invalid value"}`;
}

function icons() {
  if (window.lucide) window.lucide.createIcons();
}

function parseAppRoute(pathname = window.location.pathname) {
  const segments = pathname.split("/").filter(Boolean).map((segment) => decodeURIComponent(segment));
  const route = {
    view: "dashboard",
    kind: "all",
    filters: {},
    title: "Dashboard",
    activeListId: null,
    activeSeriesTitle: null,
    profileUserId: null,
  };
  const [section, detail] = segments;
  if (!section || section === "dashboard") return route;
  if (section === "movies") {
    return {
      ...route,
      view: "library",
      kind: "movie",
      filters: detail === "new" ? { added_within_days: 7 } : {},
      title: detail === "new" ? "New Movies" : "Movies",
    };
  }
  if (section === "music") return { ...route, view: "library", kind: "music", title: "Music" };
  if (section === "library") return { ...route, view: "library", kind: "all", title: "Library" };
  if (section === "series") {
    return { ...route, view: "series", title: "Series", activeSeriesTitle: detail || null };
  }
  if (section === "catalog") return { ...route, view: "catalog", title: "Catalog" };
  if (section === "lists") {
    return { ...route, view: "lists", title: "Lists", activeListId: detail ? Number(detail) || null : null };
  }
  if (section === "people") {
    return detail
      ? { ...route, view: "user-profile", title: "Profile", profileUserId: Number(detail) || null }
      : { ...route, view: "people", title: "People" };
  }
  if (section === "notifications") return { ...route, view: "notifications", title: "Notifications" };
  if (section === "settings") return { ...route, view: "settings", title: "Settings" };
  if (section === "feedback") return { ...route, view: "feedback", title: "Feedback" };
  if (section === "requests") return { ...route, view: "movie-requests", title: "Requests" };
  if (section === "metrics") return { ...route, view: "metrics", title: "Metrics" };
  if (section === "imports" || section === "downloads") return { ...route, view: "downloads", title: "Imports" };
  return route;
}

function applyRouteFromLocation() {
  const route = parseAppRoute();
  state.view = route.view;
  state.kind = route.kind;
  state.filters = route.filters || {};
  state.query = "";
  state.activeListId = route.activeListId;
  state.activeSeriesTitle = route.activeSeriesTitle;
  state.profileUserId = route.profileUserId;
  clearHeaderSearch();
  syncActiveNav();
  el("view-title").textContent = route.title;
  return route;
}

function routeForState() {
  if (state.view === "dashboard") return "/";
  if (state.view === "library") {
    if (state.kind === "movie") return state.filters?.added_within_days ? "/movies/new" : "/movies";
    if (state.kind === "music") return "/music";
    return "/library";
  }
  if (state.view === "series") {
    return state.activeSeriesTitle ? `/series/${encodeURIComponent(state.activeSeriesTitle)}` : "/series";
  }
  if (state.view === "catalog") return "/catalog";
  if (state.view === "lists") return state.activeListId ? `/lists/${state.activeListId}` : "/lists";
  if (state.view === "people") return "/people";
  if (state.view === "user-profile") return state.profileUserId ? `/people/${state.profileUserId}` : "/people";
  if (state.view === "notifications") return "/notifications";
  if (state.view === "settings") return "/settings";
  if (state.view === "feedback") return "/feedback";
  if (state.view === "movie-requests") return "/requests";
  if (state.view === "metrics") return "/metrics";
  if (state.view === "downloads") return "/imports";
  return "/";
}

function updateRoute(options = {}) {
  const next = routeForState();
  if (window.location.pathname === next) return;
  const method = options.replace ? "replaceState" : "pushState";
  window.history[method]({}, "", next);
}

function syncActiveNav() {
  document.querySelectorAll(".nav").forEach((nav) => nav.classList.remove("active"));
  let selector = `.nav[data-view="${state.view}"]`;
  if (state.view === "library") selector = `.nav[data-kind="${state.kind}"]`;
  if (state.view === "user-profile") selector = '.nav[data-view="people"]';
  if (state.view === "notifications") selector = "";
  const button = selector ? document.querySelector(selector) : null;
  if (button) button.classList.add("active");
}

function setupTooltips() {
  if (setupTooltips.bound) return;
  setupTooltips.bound = true;
  document.addEventListener("pointerover", handleTooltipShow, true);
  document.addEventListener("focusin", handleTooltipShow, true);
  document.addEventListener("pointerout", handleTooltipHide, true);
  document.addEventListener("focusout", handleTooltipHide, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hideTooltip();
  });
  window.addEventListener("resize", hideTooltip);
  document.addEventListener("scroll", hideTooltip, true);
}

function tooltipTargetFromEvent(event) {
  if (!(event.target instanceof Element)) return null;
  return event.target.closest("[data-tooltip], [title]");
}

function tooltipText(target) {
  const title = target.getAttribute("title");
  if (title) {
    if (!target.dataset.tooltip) target.dataset.tooltip = title;
    target.removeAttribute("title");
  }
  return target.dataset.tooltip || "";
}

function handleTooltipShow(event) {
  const target = tooltipTargetFromEvent(event);
  if (!target) return;
  scheduleTooltip(target);
}

function handleTooltipHide(event) {
  const target = tooltipTargetFromEvent(event);
  if (!target) return;
  if (event.relatedTarget instanceof Node && target.contains(event.relatedTarget)) return;
  hideTooltip();
}

function scheduleTooltip(target) {
  const text = tooltipText(target);
  if (!text) return;
  window.clearTimeout(tooltipShowTimer);
  tooltipShowTimer = window.setTimeout(() => showTooltip(target, text), tooltipDelayMs(target));
}

function tooltipDelayMs(target) {
  const button = target.closest("button, .nav");
  if (!button) return 1000;
  const hasVisibleText = Array.from(button.querySelectorAll("span")).some((span) => {
    if (span.classList.contains("nav-count") || span.classList.contains("notification-count")) return false;
    return window.getComputedStyle(span).display !== "none" && span.textContent.trim().length > 0;
  });
  return hasVisibleText ? 4000 : 1000;
}

function showTooltip(target, text = tooltipText(target)) {
  const tooltip = el("tooltip");
  if (!tooltip) return;
  if (!text) return;
  const tooltipParent = target.closest("dialog[open]") || document.body;
  if (tooltip.parentElement !== tooltipParent) tooltipParent.appendChild(tooltip);
  activeTooltipTarget?.removeAttribute("aria-describedby");
  activeTooltipTarget = target;
  target.setAttribute("aria-describedby", "tooltip");
  tooltip.textContent = text;
  tooltip.classList.remove("hidden");
  positionTooltip(target, tooltip);
}

function positionTooltip(target, tooltip) {
  const gap = 8;
  const rect = target.getBoundingClientRect();
  const tooltipRect = tooltip.getBoundingClientRect();
  let top = rect.top - tooltipRect.height - gap;
  if (top < gap) top = rect.bottom + gap;
  const left = Math.min(
    window.innerWidth - tooltipRect.width - gap,
    Math.max(gap, rect.left + rect.width / 2 - tooltipRect.width / 2),
  );
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}

function hideTooltip() {
  window.clearTimeout(tooltipShowTimer);
  tooltipShowTimer = null;
  const tooltip = el("tooltip");
  if (!tooltip) return;
  tooltip.classList.add("hidden");
  tooltip.textContent = "";
  if (tooltip.parentElement !== document.body) document.body.appendChild(tooltip);
  activeTooltipTarget?.removeAttribute("aria-describedby");
  activeTooltipTarget = null;
}

function updateOverlayScrollLock() {
  const hasDialog = Boolean(document.querySelector("dialog[open]"));
  const hasPanel = [el("notification-panel"), el("global-search-panel")].some((node) => node && !node.classList.contains("hidden"));
  const shouldLock = hasDialog || hasPanel;
  if (shouldLock) {
    const scrollbarWidth = Math.max(0, window.innerWidth - document.documentElement.clientWidth);
    document.body.style.setProperty("--overlay-scrollbar-width", `${scrollbarWidth}px`);
  } else {
    document.body.style.removeProperty("--overlay-scrollbar-width");
  }
  document.body.classList.toggle("overlay-scroll-lock", shouldLock);
}

async function withLoading(label, task) {
  const token = Symbol(label);
  state.loadingTasks.push({ token, label });
  renderLoadingIndicator();
  try {
    return await task();
  } finally {
    state.loadingTasks = state.loadingTasks.filter((item) => item.token !== token);
    renderLoadingIndicator();
  }
}

function renderLoadingIndicator() {
  const indicator = el("loading-indicator");
  const content = document.querySelector(".content");
  if (!indicator) return;
  const current = state.loadingTasks[state.loadingTasks.length - 1];
  const visible = Boolean(current);
  indicator.classList.toggle("hidden", !visible);
  indicator.querySelector("span").textContent = current?.label || "Loading";
  if (content) content.setAttribute("aria-busy", visible ? "true" : "false");
  if (visible) icons();
}

function showToast(title, detail = "", timeoutMs = 5200) {
  const stack = el("toast-stack");
  if (!stack) return;
  const toast = document.createElement("article");
  toast.className = "toast";
  toast.innerHTML = `
    <span>
      <strong>${escapeHtml(title)}</strong>
      ${detail ? `<small>${escapeHtml(detail)}</small>` : ""}
    </span>
    <button type="button" class="icon-button" title="Dismiss" aria-label="Dismiss"><i data-lucide="x"></i></button>
    <div class="toast-progress hidden" aria-hidden="true"><span></span></div>
  `;
  const remove = () => toast.remove();
  toast.querySelector("button").addEventListener("click", remove);
  const update = (nextTitle, nextDetail = "") => {
    toast.querySelector("strong").textContent = nextTitle;
    const body = toast.querySelector("span");
    let small = toast.querySelector("small");
    if (nextDetail) {
      if (!small) {
        small = document.createElement("small");
        body.appendChild(small);
      }
      small.textContent = nextDetail;
    } else if (small) {
      small.remove();
    }
  };
  const setProgress = (percent) => {
    const progress = toast.querySelector(".toast-progress");
    const fill = progress?.querySelector("span");
    if (!progress || !fill) return;
    if (percent === false) {
      progress.classList.add("hidden");
      progress.classList.remove("is-indeterminate");
      fill.style.width = "0%";
      return;
    }
    progress.classList.remove("hidden");
    if (percent == null || Number.isNaN(Number(percent))) {
      progress.classList.add("is-indeterminate");
      fill.style.width = "42%";
      return;
    }
    progress.classList.remove("is-indeterminate");
    fill.style.width = `${Math.max(0, Math.min(100, Number(percent))).toFixed(1)}%`;
  };
  stack.prepend(toast);
  if (timeoutMs > 0) window.setTimeout(remove, timeoutMs);
  icons();
  return { element: toast, update, setProgress, remove };
}

function actionMenuMarkup(actions, className = "") {
  if (!actions.length) return "";
  return `
    <details class="action-menu ${className}" data-action-menu>
      <summary title="Actions" aria-label="Actions"><i data-lucide="more-horizontal"></i></summary>
      <div class="action-menu-panel" role="menu">
        ${actions.map((action) => `
          <button type="button" data-action="${escapeHtml(action.name)}" role="menuitem">
            <i data-lucide="${escapeHtml(action.icon)}"></i><span>${escapeHtml(action.label)}</span>
          </button>
        `).join("")}
      </div>
    </details>
  `;
}

function cleanupActionMenuMarkup(label = "Fix meta", className = "") {
  if (!isAdmin()) return "";
  return actionMenuMarkup([{ name: "cleanup", icon: "wand-sparkles", label }], className);
}

function mediaActionMenuMarkup(className = "") {
  const actions = [
    { name: "download", icon: "download", label: "Download" },
    { name: "list", icon: "list-plus", label: "Add to list" },
  ];
  if (isAdmin()) actions.push({ name: "cleanup", icon: "wand-sparkles", label: "Fix meta" });
  return actionMenuMarkup(actions, className);
}

function albumActionMenuMarkup(className = "") {
  const actions = [{ name: "download", icon: "download", label: "Download" }];
  if (isAdmin()) actions.push({ name: "cleanup", icon: "wand-sparkles", label: "Fix meta" });
  return actionMenuMarkup(actions, className);
}

function seriesActionMenuMarkup(className = "") {
  const actions = [
    { name: "download", icon: "download", label: "Download" },
    { name: "list", icon: "list-plus", label: "Add to list" },
  ];
  if (isAdmin()) actions.push({ name: "cleanup", icon: "wand-sparkles", label: "Fix meta" });
  return actionMenuMarkup(actions, className);
}

function bindActionMenu(root, handlers) {
  const menu = root.querySelector("[data-action-menu]");
  if (!menu) return;
  menu.addEventListener("click", (event) => event.stopPropagation());
  menu.addEventListener("keydown", (event) => event.stopPropagation());
  const summary = menu.querySelector("summary");
  summary?.addEventListener("click", () => {
    if (!menu.open) closeActionMenus(menu);
  });
  Object.entries(handlers).forEach(([action, handler]) => {
    const button = menu.querySelector(`[data-action="${action}"]`);
    if (!button) return;
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      event.stopPropagation();
      menu.removeAttribute("open");
      await handler();
    });
  });
}

function bindCleanupActionMenu(root, handler) {
  bindActionMenu(root, { cleanup: handler });
}

function closeActionMenus(except = null) {
  document.querySelectorAll(".action-menu[open]").forEach((menu) => {
    if (menu !== except) menu.removeAttribute("open");
  });
}

function mediaIdsFromItems(items) {
  const seen = new Set();
  const ids = [];
  for (const item of items || []) {
    const id = Number(item?.id);
    if (!Number.isInteger(id) || id <= 0 || seen.has(id)) continue;
    ids.push(id);
    seen.add(id);
  }
  return ids;
}

function mergeCleanupResults(results) {
  const merged = {
    status: results.some((result) => result.status === "error") ? "error" : "ok",
    requested: 0,
    found: 0,
    missing_ids: [],
    apply: true,
    elapsed_ms: 0,
    summary: {},
    log: [],
    items: [],
  };
  for (const result of results) {
    merged.requested += Number(result.requested || 0);
    merged.found += Number(result.found || 0);
    merged.elapsed_ms += Number(result.elapsed_ms || 0);
    merged.missing_ids.push(...(result.missing_ids || []));
    merged.log.push(...(result.log || []));
    merged.items.push(...(result.items || []));
    for (const [key, value] of Object.entries(result.summary || {})) {
      merged.summary[key] = Number(merged.summary[key] || 0) + Number(value || 0);
    }
  }
  return merged;
}

async function executeCleanupMediaIds(mediaIds, options = {}) {
  const ids = mediaIdsFromItems(mediaIds.map((id) => ({ id })));
  const results = [];
  const batchSize = Math.max(1, Math.min(256, Number(options.batchSize || (ids.length > 1 ? 16 : 256))));
  for (let index = 0; index < ids.length; index += batchSize) {
    const batch = ids.slice(index, index + batchSize);
    if (batch.length === 1) {
      results.push(await api(`/api/admin/metadata-cleanup/media/${batch[0]}?apply=true`, { method: "POST" }));
    } else {
      results.push(await api("/api/admin/metadata-cleanup/batch", {
        method: "POST",
        body: JSON.stringify({ media_ids: batch, apply: true }),
      }));
    }
  }
  return mergeCleanupResults(results);
}

function cleanupMediaIds(mediaIds, label = "title", options = {}) {
  if (!isAdmin()) {
    showToast("Admin access required", "Metadata cleanup is only available to admins.");
    return null;
  }
  const ids = mediaIdsFromItems(mediaIds.map((id) => ({ id })));
  if (!ids.length) {
    showToast("Nothing to clean", "No media IDs were available for this title.");
    return null;
  }
  return enqueueMetadataCleanup({ ...options, ids, label });
}

function enqueueMetadataCleanup(task) {
  const queue = state.metadataCleanupQueue;
  return new Promise((resolve) => {
    const queuedTask = {
      id: ++queue.sequence,
      ids: task.ids,
      label: task.label || "title",
      batchSize: task.batchSize,
      onStart: task.onStart,
      onComplete: task.onComplete,
      onError: task.onError,
      resolve,
      toast: showToast("Cleanup queued", metadataCleanupQueuedDetail(task.label || "title", queue.items.length + 1), 0),
    };
    queue.items.push(queuedTask);
    updateMetadataCleanupQueueToasts();
    void processMetadataCleanupQueue();
  });
}

function metadataCleanupQueuedDetail(label, position) {
  return `${label} · ${position === 1 ? "next" : `position ${position}`} in queue`;
}

function updateMetadataCleanupQueueToasts() {
  state.metadataCleanupQueue.items.forEach((task, index) => {
    task.toast?.update("Cleanup queued", metadataCleanupQueuedDetail(task.label, index + 1));
    task.toast?.setProgress(false);
  });
}

async function processMetadataCleanupQueue() {
  const queue = state.metadataCleanupQueue;
  if (queue.running) return;
  queue.running = true;
  try {
    while (queue.items.length) {
      const task = queue.items.shift();
      queue.active = task;
      updateMetadataCleanupQueueToasts();
      task.toast?.update("Cleaning meta", `${task.label} · ${pluralize(task.ids.length, "item")}`);
      task.toast?.setProgress(null);
      try {
        await task.onStart?.();
        const result = await executeCleanupMediaIds(task.ids, { batchSize: task.batchSize });
        await task.onComplete?.(result);
        const errors = Number(result?.summary?.ai_label_errors || 0);
        task.toast?.update(errors ? "Cleanup had errors" : "Cleanup complete", `${task.label}: ${cleanupResultDetail(result)}`);
        task.toast?.setProgress(100);
        window.setTimeout(() => task.toast?.remove(), errors ? 9000 : 5200);
        task.resolve(result);
      } catch (error) {
        await task.onError?.(error);
        task.toast?.update("Cleanup failed", `${task.label}: ${error.message}`);
        task.toast?.setProgress(false);
        window.setTimeout(() => task.toast?.remove(), 9000);
        task.resolve(null);
      } finally {
        queue.active = null;
        updateMetadataCleanupQueueToasts();
      }
    }
  } finally {
    queue.running = false;
    queue.active = null;
  }
}

function cleanupResultDetail(result) {
  const summary = result?.summary || {};
  const total = Number(summary.ai_label_total || result?.found || 0);
  const changed = Number(summary.ai_label_changes || 0);
  const cleaned = Number(summary.ai_labels || 0);
  const errors = Number(summary.ai_label_errors || 0);
  const artwork = Number(summary.ai_label_artwork || 0);
  const metadata = Number(summary.ai_label_metadata || 0);
  const albumRepairs = Number(summary.album_repairs || 0);
  const parts = [`${formatNumber(total)} checked`, `${formatNumber(changed)} changed`];
  if (cleaned) parts.push(`${formatNumber(cleaned)} clean`);
  if (metadata) parts.push(`${pluralize(metadata, "synopsis", "synopses")} refreshed`);
  if (artwork) parts.push(`${pluralize(artwork, "artwork item")} fetched`);
  if (albumRepairs) parts.push(`${pluralize(albumRepairs, "album split")} merged`);
  if (errors) parts.push(`${pluralize(errors, "batch")} failed`);
  return parts.join(" · ");
}

async function cleanupMediaItem(item, options = {}) {
  if (!item?.id) return null;
  const card = options.card || null;
  return cleanupMediaIds([item.id], displayTitle(item) || "title", {
    ...options,
    onStart: async () => {
      card?.classList.add("is-cleanup-running");
      await options.onStart?.();
    },
    onComplete: async (result) => {
      card?.classList.remove("is-cleanup-running");
      if (card?.isConnected) await refreshMediaCard(card, item.id);
      await options.onComplete?.(result);
    },
    onError: async (error) => {
      card?.classList.remove("is-cleanup-running");
      await options.onError?.(error);
    },
  });
}

function downloadMediaId(id) {
  if (!id) return;
  const link = document.createElement("a");
  link.href = `/api/media/${id}/download`;
  link.download = "";
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function downloadMediaItems(items, label = "media") {
  const ids = mediaIdsFromItems(items || []);
  if (!ids.length) {
    showToast("Nothing to download", "No media files were available.");
    return;
  }
  ids.forEach((id, index) => {
    window.setTimeout(() => downloadMediaId(id), index * 180);
  });
  if (ids.length > 1) {
    showToast("Download started", `${label}: ${pluralize(ids.length, "file")}`, 4200);
  }
}

function downloadMediaItem(item) {
  if (!item?.id) return;
  downloadMediaItems([item], displayTitle(item) || "media");
}

async function boot() {
  try {
    state.user = await api("/api/me");
  } catch (error) {
    if (error.status === 401) {
      showAuth();
    } else {
      showBootError(error);
    }
    bindEvents();
    icons();
    return;
  }
  showApp();
  restoreSidebarState();
  applyRouteFromLocation();
  await loadInitialAppData();
  startNotificationPolling();
  bindEvents();
  icons();
}

async function loadInitialAppData() {
  const results = await Promise.allSettled([
    loadStatus(),
    loadCurrentView(),
    loadSidebarCounts(),
    loadNotifications({ silent: true }),
  ]);
  const failure = results.find((result) => result.status === "rejected");
  if (failure) {
    showToast("Some data failed to load", failure.reason?.message || "Refresh to try again.", 8000);
  }
}

function bindEvents() {
  setupTooltips();
  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.addEventListener("close", updateOverlayScrollLock);
    dialog.addEventListener("cancel", () => window.setTimeout(updateOverlayScrollLock, 0));
  });
  el("auth-login-tab").addEventListener("click", () => setAuthMode("login"));
  el("auth-register-tab").addEventListener("click", () => setAuthMode("register"));
  el("auth-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    await authenticate(state.authMode);
  });
  el("logout").addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" });
    showAuth();
  });
  el("notification-bell").addEventListener("click", toggleNotificationPanel);
  el("mark-notifications-read").addEventListener("click", markNotificationsRead);
  el("mark-page-notifications-read").addEventListener("click", markNotificationsRead);
  el("all-notifications-link").addEventListener("click", showNotificationsPage);
  el("feedback-open").addEventListener("click", openFeedbackDialog);
  el("feedback-close").addEventListener("click", closeFeedbackDialog);
  el("feedback-cancel").addEventListener("click", closeFeedbackDialog);
  el("feedback-form").addEventListener("submit", submitFeedback);
  el("feedback-dialog").addEventListener("click", (event) => {
    if (event.target === el("feedback-dialog")) closeFeedbackDialog();
  });
  el("admin-detail-close").addEventListener("click", closeAdminDetailDialog);
  el("admin-detail-dialog").addEventListener("click", (event) => {
    if (event.target === el("admin-detail-dialog")) closeAdminDetailDialog();
  });
  document.addEventListener("click", (event) => {
    if (!(event.target instanceof Element)) return;
    if (!event.target.closest("#notification-panel") && !event.target.closest("#notification-bell")) {
      closeNotificationPanel();
    }
    if (!event.target.closest(".global-search")) {
      closeGlobalSearchPanel();
    }
    if (!event.target.closest(".action-menu")) {
      closeActionMenus();
    }
  });
  document.addEventListener("click", (event) => {
    if (event.target.closest("#sidebar-toggle")) toggleSidebar();
  });
  window.addEventListener("resize", () => {
    if (!el("notification-panel").classList.contains("hidden")) positionNotificationPanel();
  });
  document.querySelectorAll(".nav").forEach((button) => {
    button.addEventListener("click", async () => {
      if (button.dataset.adminOnly && !isAdmin()) {
        showToast("Admin access required", "Imports and scans are only available to admins.");
        return;
      }
      activateNav(button);
      state.view = button.dataset.view || "library";
      state.kind = button.dataset.kind || "all";
      state.filters = {};
      state.query = "";
      state.profileUserId = null;
      state.activeSeriesTitle = null;
      if (state.view !== "lists") state.activeListId = null;
      clearHeaderSearch();
      el("view-title").textContent = button.querySelector("span").textContent;
      updateRoute();
      await loadCurrentView();
    });
  });
  const debouncedGlobalSearch = debounce(runGlobalSearch, 260);
  el("search").addEventListener("input", (event) => {
    const query = event.target.value.trim();
    state.query = "";
    if (query.length < 2) {
      state.searchToken += 1;
      state.searchResults = { local: [], remote: [] };
      closeGlobalSearchPanel();
      return;
    }
    renderGlobalSearchLoading(query);
    debouncedGlobalSearch(query);
  });
  el("search").addEventListener("focus", () => {
    if (el("search").value.trim().length >= 2) renderGlobalSearchResults();
  });
  el("search").addEventListener("keydown", handleGlobalSearchKeydown);
  const debouncedPeopleSearch = debounce(loadPeopleUsers, 220);
  el("people-search").addEventListener("input", (event) => {
    state.peopleQuery = event.target.value.trim();
    debouncedPeopleSearch();
  });
  el("profile-back").addEventListener("click", showPeoplePage);
  el("scan").addEventListener("click", () => {
    runLibraryJob("/api/libraries/scan", "Scan complete");
  });
  el("new-movies-link").addEventListener("click", () => showNewMovies());
  el("dashboard-list-form").addEventListener("submit", createDashboardList);
  el("lists-page-form").addEventListener("submit", createListFromListsPage);
  el("sidebar-resume").addEventListener("click", resumeCurrentPlayback);
  el("close-player").addEventListener("click", closePlayer);
  el("media-detail-dialog").addEventListener("click", (event) => {
    if (event.target === el("media-detail-dialog")) el("media-detail-dialog").close();
  });
  el("player-dialog").addEventListener("cancel", (event) => {
    event.preventDefault();
    if (isSubtitleDialogOpen()) {
      closeSubtitleDialog();
      return;
    }
    closePlayer();
  });
  el("player-dialog").addEventListener("click", (event) => {
    if (event.target === el("player-dialog")) minimizePlayer();
  });
  el("mini-player-restore").addEventListener("click", restorePlayerFromMini);
  el("mini-player-restore-control").addEventListener("click", restorePlayerFromMini);
  el("mini-player-stage").addEventListener("click", restorePlayerFromMini);
  el("mini-player-play").addEventListener("click", toggleCurrentPlayback);
  el("mini-player-close").addEventListener("click", closePlayer);
  el("bar-play").addEventListener("click", toggleCurrentPlayback);
  el("bar-prev-item").addEventListener("click", () => playPreviousPlaybackItem());
  el("bar-back").addEventListener("click", () => seekRelative(-10));
  el("bar-forward").addEventListener("click", () => seekRelative(30));
  el("bar-next-item").addEventListener("click", () => playNextPlaybackItem());
  el("bar-stop").addEventListener("click", closePlayer);
  el("bar-fullscreen").addEventListener("click", togglePlayerFullscreen);
  el("bar-volume").addEventListener("input", (event) => setPlayerVolume(Number(event.target.value)));
  el("bar-seek").addEventListener("input", handleSeekInput);
  el("audio-track-select").addEventListener("change", handleAudioTrackChange);
  el("direct-play").addEventListener("click", () => startDirectPlayback());
  el("hls-play").addEventListener("click", () => startHlsPlayback());
  el("music-prev").addEventListener("click", () => playPreviousMusicTrack());
  el("music-shuffle").addEventListener("click", toggleMusicShuffle);
  el("music-next").addEventListener("click", () => playNextMusicTrack());
  el("add-selected-to-list").addEventListener("click", () => {
    if (state.selected) openListDialog(mediaListPayload(state.selected));
  });
  el("recommend-selected").addEventListener("click", () => {
    if (state.selected) openRecommendDialog(mediaRecommendationPayload(state.selected));
  });
  el("close-list-dialog").addEventListener("click", () => el("list-dialog").close());
  el("list-create-form").addEventListener("submit", createListFromDialog);
  el("close-recommend-dialog").addEventListener("click", () => el("recommend-dialog").close());
  el("close-ai-recommend-dialog").addEventListener("click", () => el("ai-recommend-dialog").close());
  el("close-ai-list-dialog").addEventListener("click", () => el("ai-list-dialog").close());
  el("ai-list-generate").addEventListener("click", () => requestAiListDraft());
  el("ai-list-create").addEventListener("click", createAiListFromDraft);
  el("ai-list-temporary").addEventListener("change", () => {
    state.aiList.temporary = el("ai-list-temporary").checked;
    updateAiListControls(false);
  });
  el("open-subtitle-dialog").addEventListener("click", openSubtitleDialog);
  el("close-subtitle-dialog").addEventListener("click", closeSubtitleDialog);
  el("subtitle-dialog").addEventListener("click", (event) => {
    if (event.target === el("subtitle-dialog")) closeSubtitleDialog();
  });
  el("ai-recommend-next").addEventListener("click", () => requestAiRecommendation({
    excludeCurrent: true,
    statusLabel: "Finding next...",
    loadingTitle: "Looking for the next recommendation",
    loadingDetail: "Skipping this title and reading the rest of your library.",
  }));
  el("ai-recommend-watched").addEventListener("click", markAiRecommendationWatched);
  el("ai-recommend-refine").addEventListener("click", () => requestAiRecommendation({
    excludeCurrent: true,
    statusLabel: "Refining...",
    loadingTitle: "Refining recommendation",
    loadingDetail: "Using your guidance to find a better match.",
  }));
  el("ai-recommend-open").addEventListener("click", () => {
    const item = state.aiRecommendation.item;
    if (!item?.id) return;
    el("ai-recommend-dialog").close();
    openPlayer(item.id);
  });
  el("recommend-search").addEventListener("input", (event) => {
    state.recommendFriendQuery = event.target.value.trim();
    renderRecommendFriends();
  });
  el("send-recommendations").addEventListener("click", sendSelectedRecommendations);
  el("subtitle-search").addEventListener("submit", searchSubtitles);
  el("download-form").addEventListener("submit", createDownload);
  el("settings-show-activity").addEventListener("change", saveUserSettings);
  el("settings-show-taste").addEventListener("change", saveUserSettings);
  el("settings-avatar-upload").addEventListener("click", () => el("settings-avatar-input").click());
  el("settings-avatar-input").addEventListener("change", uploadSelectedAvatar);
  el("settings-avatar-clear").addEventListener("click", clearAvatar);
  el("settings-save-taste").addEventListener("click", saveMovieTaste);
  el("metadata-cleanup-run").addEventListener("click", runMetadataCleanup);
  el("api-token-form").addEventListener("submit", createApiToken);
  window.addEventListener("pagehide", () => sendPlaybackBeacon("progress"));
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") sendPlaybackBeacon("progress");
  });
  const playerMain = document.querySelector("#player-dialog .player-main");
  if (playerMain) {
    playerMain.addEventListener("pointermove", handleFullscreenActivity);
    playerMain.addEventListener("pointerdown", handleFullscreenActivity);
  }
  el("player-stage").addEventListener("pointerenter", () => {
    if (state.selected?.kind !== "music") state.playerStageHover = true;
  });
  el("player-stage").addEventListener("pointerleave", () => {
    state.playerStageHover = false;
  });
  el("player-stage").addEventListener("click", handlePlayerStageClick);
  el("player-stage").addEventListener("dblclick", handlePlayerStageDoubleClick);
  document.addEventListener("keydown", handleFullscreenActivity);
  document.addEventListener("keydown", handlePlaybackKeyboard, true);
  document.addEventListener("keyup", suppressPlaybackKeyboardDefault, true);
  document.addEventListener("wheel", handlePlaybackWheel, { passive: false });
  window.addEventListener("popstate", async () => {
    applyRouteFromLocation();
    await loadCurrentView();
  });
  document.addEventListener("fullscreenchange", handleFullscreenChange);
  document.addEventListener("webkitfullscreenchange", handleFullscreenChange);
}

function setAuthMode(mode) {
  state.authMode = mode === "register" ? "register" : "login";
  const isRegister = state.authMode === "register";
  el("auth-title").textContent = isRegister ? "Create account" : "Sign in";
  el("auth-subtitle").textContent = isRegister ? "Open registration is enabled." : "Use your Home TV account.";
  el("password").autocomplete = isRegister ? "new-password" : "current-password";
  el("auth-submit").innerHTML = isRegister
    ? '<i data-lucide="user-plus"></i><span>Create account</span>'
    : '<i data-lucide="log-in"></i><span>Sign in</span>';
  el("auth-login-tab").classList.toggle("active", !isRegister);
  el("auth-register-tab").classList.toggle("active", isRegister);
  el("auth-login-tab").setAttribute("aria-selected", String(!isRegister));
  el("auth-register-tab").setAttribute("aria-selected", String(isRegister));
  el("auth-error").textContent = "";
  icons();
}

function validateAuthPayload(payload) {
  if (!payload.username) return "Enter a username.";
  if (payload.username.length < 2) return "Username must be at least 2 characters.";
  if (!payload.password) return "Enter a password.";
  if (payload.password.length < 8) return "Password must be at least 8 characters.";
  return "";
}

async function authenticate(mode) {
  el("auth-error").textContent = "";
  const payload = {
    username: el("username").value.trim(),
    password: el("password").value,
  };
  const validationError = validateAuthPayload(payload);
  if (validationError) {
    el("auth-error").textContent = validationError;
    return;
  }
  try {
    state.user = await api(`/api/auth/${mode}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    showApp();
    restoreSidebarState();
    applyRouteFromLocation();
    await loadInitialAppData();
    startNotificationPolling();
  } catch (error) {
    el("auth-error").textContent = error.message;
  }
}

function showBootError(error) {
  const boot = el("boot");
  const message = boot?.querySelector(".boot-panel span:last-child");
  if (message) message.textContent = error?.message ? `Could not load Home TV: ${error.message}` : "Could not load Home TV";
  boot?.classList.remove("hidden");
  el("auth").classList.add("hidden");
  el("app").classList.add("hidden");
}

function showAuth() {
  stopNotificationPolling();
  document.body.classList.remove("overlay-scroll-lock");
  closeGlobalSearchPanel();
  closeNotificationPanel();
  setAuthMode("login");
  el("boot").classList.add("hidden");
  el("auth").classList.remove("hidden");
  el("app").classList.add("hidden");
}

function showApp() {
  el("boot").classList.add("hidden");
  el("auth").classList.add("hidden");
  el("app").classList.remove("hidden");
  el("signed-in").textContent = [state.user?.username, state.user?.role === "admin" ? "admin" : ""].filter(Boolean).join(" · ");
  renderBrandMark();
  applyRoleUi();
}

function renderBrandMark() {
  const mark = el("brand-mark");
  if (!mark) return;
  if (state.user?.avatar_url) {
    mark.classList.add("has-avatar");
    mark.innerHTML = `<img src="${escapeHtml(state.user.avatar_url)}" alt="" loading="lazy" />`;
  } else {
    mark.classList.remove("has-avatar");
    mark.textContent = "HT";
  }
}

function isAdmin() {
  return state.user?.role === "admin";
}

function isInteractiveTarget(target) {
  return target instanceof Element && Boolean(target.closest("button, a, input, select, textarea, summary, .action-menu"));
}

function applyRoleUi() {
  document.querySelectorAll("[data-admin-only]").forEach((node) => {
    node.classList.toggle("hidden", !isAdmin());
  });
}

function restoreSidebarState() {
  setSidebarCollapsed(readStorage("home-tv-sidebar") === "collapsed");
}

function toggleSidebar() {
  setSidebarCollapsed(!el("app").classList.contains("sidebar-collapsed"));
}

function setSidebarCollapsed(collapsed) {
  el("app").classList.toggle("sidebar-collapsed", collapsed);
  writeStorage("home-tv-sidebar", collapsed ? "collapsed" : "expanded");
  const button = el("sidebar-toggle");
  const icon = collapsed ? "panel-left-open" : "panel-left-close";
  const label = collapsed ? "Expand sidebar" : "Collapse sidebar";
  button.setAttribute("aria-label", label);
  button.setAttribute("title", label);
  button.dataset.tooltip = label;
  button.innerHTML = `<i data-lucide="${icon}"></i>`;
  icons();
}

function readStorage(key) {
  try {
    return localStorage.getItem(key);
  } catch (_) {
    return null;
  }
}

function writeStorage(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (_) {
    // Sidebar state is an enhancement only.
  }
}

function activateNav(button) {
  document.querySelectorAll(".nav").forEach((nav) => nav.classList.remove("active"));
  button.classList.add("active");
}

async function loadStatus() {
  const status = await api("/api/status");
  const existing = status.libraries.filter((library) => library.exists).map((library) => library.name);
  const providers = status.subtitle_providers?.filter((provider) => provider.configured).map((provider) => provider.label) || [];
  const subtitleText = providers.length ? `Subtitles: ${providers.join(", ")}` : "Subtitles: no provider keys";
  el("status-line").textContent = `${existing.length ? existing.join(" / ") : "No mounted libraries found"} · ${subtitleText}`;
}

async function runGlobalSearch(query) {
  const token = ++state.searchToken;
  try {
    const data = await api(`/api/search?${new URLSearchParams({ q: query, limit: "7" })}`);
    if (token !== state.searchToken || el("search").value.trim() !== query) return;
    state.searchResults = {
      local: data.local || [],
      remote: data.remote || [],
    };
    state.searchActiveIndex = -1;
    renderGlobalSearchResults();
  } catch (error) {
    if (token !== state.searchToken) return;
    renderGlobalSearchError(error.message);
  }
}

function renderGlobalSearchLoading(query) {
  const panel = el("global-search-panel");
  panel.classList.remove("hidden");
  el("search").setAttribute("aria-expanded", "true");
  panel.innerHTML = `
    <div class="search-state">
      <i data-lucide="loader-circle"></i>
      <span>Searching ${escapeHtml(query)}</span>
    </div>
  `;
  updateOverlayScrollLock();
  icons();
}

function renderGlobalSearchError(message) {
  const panel = el("global-search-panel");
  panel.classList.remove("hidden");
  el("search").setAttribute("aria-expanded", "true");
  panel.innerHTML = `<div class="search-state error-state">${escapeHtml(message)}</div>`;
  updateOverlayScrollLock();
}

function renderGlobalSearchResults() {
  const panel = el("global-search-panel");
  const local = state.searchResults.local || [];
  const remote = state.searchResults.remote || [];
  if (!local.length && !remote.length) {
    panel.classList.remove("hidden");
    el("search").setAttribute("aria-expanded", "true");
    panel.innerHTML = '<div class="search-state">No matches found.</div>';
    updateOverlayScrollLock();
    return;
  }
  panel.classList.remove("hidden");
  el("search").setAttribute("aria-expanded", "true");
  const groups = [];
  if (local.length) groups.push(searchGroupMarkup("In your library", local, 0));
  if (remote.length) {
    const offset = local.length;
    groups.push(`<div class="search-divider"><span></span><small>Discover</small><span></span></div>`);
    groups.push(searchGroupMarkup("Public results", remote, offset));
  }
  panel.innerHTML = groups.join("");
  updateOverlayScrollLock();
  panel.querySelectorAll("[data-search-index]").forEach((button) => {
    button.addEventListener("click", () => openGlobalSearchItem(Number(button.dataset.searchIndex)));
  });
  panel.querySelectorAll("[data-request-index]").forEach((button) => {
    button.addEventListener("click", () => requestSearchMovie(Number(button.dataset.requestIndex), button));
  });
  icons();
}

function searchGroupMarkup(label, items, offset) {
  return `
    <div class="search-group">
      <p>${escapeHtml(label)}</p>
      ${items.map((item, index) => searchResultMarkup(item, offset + index)).join("")}
    </div>
  `;
}

function searchResultMarkup(item, index) {
  const active = index === state.searchActiveIndex ? " active" : "";
  const requestButton = searchRequestButtonMarkup(item, index);
  return `
    <div class="search-result-row${active}">
      <button type="button" class="search-result${active}" data-search-index="${index}">
        <span class="search-result-art">${searchResultArt(item)}</span>
        <span class="search-result-copy">
          <strong>${escapeHtml(item.title || "Untitled")}</strong>
          <small>${escapeHtml(item.subtitle || searchResultKindLabel(item))}</small>
        </span>
        <span class="search-result-source">${escapeHtml(item.scope === "remote" ? item.provider || "Public" : searchResultKindLabel(item))}</span>
      </button>
      ${requestButton}
    </div>
  `;
}

function searchRequestButtonMarkup(item, index) {
  if (item.scope !== "remote" || item.requestable !== true || item.type !== "movie") return "";
  const status = item.request_status || "";
  if (status) {
    const label = { pending: "Requested", handled: "Handled", added: "Added" }[status] || "Requested";
    const icon = { pending: "clock", handled: "check", added: "library" }[status] || "clock";
    return `<button type="button" class="search-result-request" disabled data-tooltip="${escapeHtml(label)}" aria-label="${escapeHtml(label)}"><i data-lucide="${icon}"></i><span>${escapeHtml(label)}</span></button>`;
  }
  return `
    <button type="button" class="search-result-request" data-request-index="${index}" data-tooltip="Request movie" aria-label="Request ${escapeHtml(item.title || "movie")}">
      <i data-lucide="send"></i><span>Request</span>
    </button>
  `;
}

function searchResultArt(item) {
  const fallback = searchResultIcon(item);
  if (item.image_media_id) return posterImageMarkup(item.image_media_id, fallback);
  if (item.image_url) return `<img src="${escapeHtml(item.image_url)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.parentElement.querySelector('img')?.remove(); this.parentElement.insertAdjacentHTML('afterbegin', '<i data-lucide=&quot;${fallback}&quot;></i>'); window.lucide && window.lucide.createIcons();" />`;
  return `<i data-lucide="${fallback}"></i>`;
}

function searchResultIcon(item) {
  if (item.type === "series" || item.kind === "tv") return "tv";
  if (item.type === "album" || item.kind === "music") return "disc-3";
  return "film";
}

function searchResultKindLabel(item) {
  if (item.type === "series") return "Series";
  if (item.type === "album") return "Album";
  if (item.kind === "music") return "Music";
  if (item.kind === "tv") return "Episode";
  return "Movie";
}

function globalSearchItems() {
  return [...(state.searchResults.local || []), ...(state.searchResults.remote || [])];
}

function handleGlobalSearchKeydown(event) {
  const items = globalSearchItems();
  if (event.key === "Escape") {
    closeGlobalSearchPanel();
    el("search").blur();
    return;
  }
  if (!items.length) return;
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const direction = event.key === "ArrowDown" ? 1 : -1;
    state.searchActiveIndex = (state.searchActiveIndex + direction + items.length) % items.length;
    renderGlobalSearchResults();
    return;
  }
  if (event.key === "Enter") {
    event.preventDefault();
    openGlobalSearchItem(state.searchActiveIndex >= 0 ? state.searchActiveIndex : 0);
  }
}

function closeGlobalSearchPanel() {
  const panel = el("global-search-panel");
  if (panel) panel.classList.add("hidden");
  if (el("search")) el("search").setAttribute("aria-expanded", "false");
  state.searchActiveIndex = -1;
  updateOverlayScrollLock();
}

function clearHeaderSearch() {
  const input = el("search");
  if (input) input.value = "";
  state.searchResults = { local: [], remote: [] };
  state.searchToken += 1;
  closeGlobalSearchPanel();
}

async function openGlobalSearchItem(index) {
  const item = globalSearchItems()[index];
  if (!item) return;
  clearHeaderSearch();
  if (item.scope === "remote") {
    if (item.external_url) window.open(item.external_url, "_blank", "noopener");
    return;
  }
  if (item.type === "series" && item.series?.show_title) {
    await showSeriesDetail(item.series.show_title);
    return;
  }
  if (item.type === "album" && item.album) {
    await showAlbumDetail(item.album);
    return;
  }
  if (item.media?.id) openMediaItem(item.media);
}

async function requestSearchMovie(index, button) {
  const item = globalSearchItems()[index];
  if (!item || item.scope !== "remote") return;
  button.disabled = true;
  try {
    const result = await api("/api/movie-requests", {
      method: "POST",
      body: JSON.stringify({
        title: item.title || "Untitled",
        year: item.year || null,
        provider: item.provider || null,
        subtitle: item.subtitle || null,
        external_url: item.external_url || null,
        image_url: item.image_url || null,
      }),
    });
    item.request_status = result.request?.status || "pending";
    item.request_id = result.request?.id || null;
    showToast(result.created ? "Movie requested" : "Movie already requested", item.title || "");
    renderGlobalSearchResults();
    await loadSidebarCounts();
  } catch (error) {
    button.disabled = false;
    showToast("Request failed", error.message, 8000);
  }
}

async function loadSidebarCounts() {
  const data = await api("/api/sidebar");
  state.sidebarCounts = data.counts || {};
  renderSidebarCounts();
}

function renderSidebarCounts() {
  document.querySelectorAll("[data-count-key]").forEach((button) => {
    const count = Number(state.sidebarCounts[button.dataset.countKey] || 0);
    const badge = button.querySelector(".nav-count");
    if (!badge) return;
    badge.textContent = formatCompactCount(count);
    badge.classList.toggle("hidden", count <= 0);
    const label = button.dataset.tooltipBase || button.dataset.tooltip || button.querySelector("span")?.textContent || "";
    button.dataset.tooltipBase = label;
    const tooltip = count > 0 ? `${label} (${formatNumber(count)})` : label;
    button.dataset.tooltip = tooltip;
    button.title = tooltip;
  });
  const notificationCount = el("notification-count");
  const unread = Number(state.sidebarCounts.notifications ?? state.unreadNotifications ?? 0);
  notificationCount.textContent = formatCompactCount(unread);
  notificationCount.classList.toggle("hidden", unread <= 0);
}

async function loadNotifications(options = {}) {
  const previousUnread = state.unreadNotifications;
  const params = new URLSearchParams({ limit: String(options.limit || 60) });
  const data = await api(`/api/notifications?${params}`);
  state.notifications = data.items || [];
  state.unreadNotifications = Number(data.unread_count || 0);
  state.sidebarCounts.notifications = state.unreadNotifications;
  renderNotifications();
  if (state.view === "notifications") renderNotificationsPage();
  renderSidebarCounts();
  if (!options.silent && state.unreadNotifications > previousUnread) {
    const newest = state.notifications.find((item) => !item.read);
    if (newest) showToast(newest.title, newest.body || notificationTypeLabel(newest.event_type));
  }
}

function startNotificationPolling() {
  stopNotificationPolling();
  state.notificationPoll = window.setInterval(() => {
    if (state.user) loadNotifications().catch(() => {});
  }, 30000);
}

function stopNotificationPolling() {
  if (!state.notificationPoll) return;
  window.clearInterval(state.notificationPoll);
  state.notificationPoll = null;
}

function toggleNotificationPanel(event) {
  event.stopPropagation();
  const panel = el("notification-panel");
  const open = panel.classList.contains("hidden");
  if (open) positionNotificationPanel();
  panel.classList.toggle("hidden", !open);
  el("notification-bell").setAttribute("aria-expanded", String(open));
  updateOverlayScrollLock();
  if (open) loadNotifications({ silent: true }).catch(() => {});
}

function positionNotificationPanel() {
  const panel = el("notification-panel");
  const bell = el("notification-bell");
  if (!panel || !bell) return;
  const rect = bell.getBoundingClientRect();
  const top = Math.max(8, Math.min(window.innerHeight - 140, rect.bottom + 8));
  panel.style.setProperty("--notification-panel-top", `${top}px`);
}

function closeNotificationPanel() {
  el("notification-panel").classList.add("hidden");
  el("notification-bell").setAttribute("aria-expanded", "false");
  updateOverlayScrollLock();
}

function renderNotifications() {
  const list = el("notification-list");
  list.innerHTML = "";
  const notifications = state.notifications || [];
  el("notification-empty").classList.toggle("hidden", notifications.length > 0);
  el("notification-summary").textContent = state.unreadNotifications
    ? `${pluralize(state.unreadNotifications, "unread event")}`
    : "Everything is read";
  el("mark-notifications-read").disabled = state.unreadNotifications <= 0;
  for (const notification of notifications.slice(0, 5)) {
    list.appendChild(notificationRow(notification));
  }
  icons();
}

function notificationRow(notification) {
  const row = document.createElement("button");
  row.type = "button";
  row.className = `notification-row ${notification.read ? "" : "unread"}`;
  row.innerHTML = `
    <span class="notification-icon"><i data-lucide="${notificationIcon(notification.event_type)}"></i></span>
    <span>
      <strong>${escapeHtml(notification.title)}</strong>
      <small>${escapeHtml([notification.body, formatDate(notification.created_at)].filter(Boolean).join(" · "))}</small>
    </span>
  `;
  row.addEventListener("click", () => openNotification(notification));
  return row;
}

async function showNotificationsPage() {
  closeNotificationPanel();
  state.view = "notifications";
  state.kind = "all";
  state.filters = {};
  state.query = "";
  state.activeListId = null;
  state.activeSeriesTitle = null;
  state.profileUserId = null;
  clearHeaderSearch();
  syncActiveNav();
  el("view-title").textContent = "Notifications";
  updateRoute();
  await loadCurrentView();
}

async function loadNotificationsPage() {
  await loadNotifications({ silent: true, limit: 100 });
  renderNotificationsPage();
}

function renderNotificationsPage() {
  const list = el("notifications-page-list");
  if (!list) return;
  const notifications = state.notifications || [];
  list.innerHTML = "";
  el("notifications-page-empty").classList.toggle("hidden", notifications.length > 0);
  el("notifications-page-summary").textContent = state.unreadNotifications
    ? `${pluralize(state.unreadNotifications, "unread event")}`
    : "Everything is read";
  el("mark-page-notifications-read").disabled = state.unreadNotifications <= 0;
  for (const notification of notifications) {
    list.appendChild(notificationRow(notification));
  }
  icons();
}

async function openNotification(notification) {
  if (!notification.read) {
    await api(`/api/notifications/${notification.id}/read`, {
      method: "PUT",
      body: JSON.stringify({ read: true }),
    });
    await loadNotifications({ silent: true });
    await loadSidebarCounts();
  }
  closeNotificationPanel();
  const metadata = notification.metadata || {};
  if (metadata.list_id && String(notification.event_type || "").startsWith("list_")) {
    await showListsPage(metadata.list_id);
  } else if (metadata.media_id) {
    await openMediaById(metadata.media_id);
  } else if (metadata.show_title) {
    await showSeriesDetail(metadata.show_title);
  } else if (["recommendation", "friend_request", "friend_request_accepted"].includes(notification.event_type)) {
    const peopleNav = document.querySelector('.nav[data-view="people"]');
    if (peopleNav) activateNav(peopleNav);
    state.view = "people";
    state.kind = "all";
    el("view-title").textContent = "People";
    updateRoute();
    await loadCurrentView();
  } else if (metadata.list_id) {
    await showListsPage(metadata.list_id);
  }
}

async function markNotificationsRead() {
  await api("/api/notifications/read", { method: "PUT" });
  await loadNotifications({ silent: true });
  await loadSidebarCounts();
}

function notificationIcon(type) {
  return {
    library_scan: "scan-line",
    list_created: "list-plus",
    list_item_added: "list-checks",
    list_item_removed: "list-x",
    recommendation: "send",
    friend_request: "user-plus",
    friend_request_accepted: "user-check",
    download_queued: "download",
    feedback_handled: "message-square-check",
  }[type] || "bell";
}

function notificationTypeLabel(type) {
  return String(type || "event").replace(/_/g, " ");
}

async function loadCurrentView() {
  hideViews();
  if (state.view === "downloads") {
    if (!isAdmin()) {
      showToast("Admin access required", "Imports are only available to admins.");
      state.view = "dashboard";
      state.kind = "all";
      state.filters = {};
      el("view-title").textContent = "Dashboard";
      updateRoute({ replace: true });
      el("dashboard-view").classList.remove("hidden");
      await loadDashboard();
      return;
    }
    el("downloads-view").classList.remove("hidden");
    await loadDownloads();
    return;
  }
  if (state.view === "metrics") {
    if (!isAdmin()) {
      showToast("Admin access required", "Metrics are only available to admins.");
      state.view = "dashboard";
      state.kind = "all";
      state.filters = {};
      el("view-title").textContent = "Dashboard";
      updateRoute({ replace: true });
      el("dashboard-view").classList.remove("hidden");
      await loadDashboard();
      return;
    }
    el("metrics-view").classList.remove("hidden");
    await loadAppMetrics();
    return;
  }
  if (state.view === "feedback") {
    if (!isAdmin()) {
      showToast("Admin access required", "Feedback is only available to admins.");
      state.view = "dashboard";
      state.kind = "all";
      state.filters = {};
      el("view-title").textContent = "Dashboard";
      updateRoute({ replace: true });
      el("dashboard-view").classList.remove("hidden");
      await loadDashboard();
      return;
    }
    el("feedback-view").classList.remove("hidden");
    await loadFeedback();
    return;
  }
  if (state.view === "movie-requests") {
    if (!isAdmin()) {
      showToast("Admin access required", "Movie requests are only available to admins.");
      state.view = "dashboard";
      state.kind = "all";
      state.filters = {};
      el("view-title").textContent = "Dashboard";
      updateRoute({ replace: true });
      el("dashboard-view").classList.remove("hidden");
      await loadDashboard();
      return;
    }
    el("movie-requests-view").classList.remove("hidden");
    await loadMovieRequests();
    return;
  }
  if (state.view === "notifications") {
    el("notifications-view").classList.remove("hidden");
    await loadNotificationsPage();
    return;
  }
  if (state.view === "catalog") {
    el("catalog-view").classList.remove("hidden");
    await loadCatalog();
    return;
  }
  if (state.view === "lists") {
    el("lists-view").classList.remove("hidden");
    await loadListsPage();
    return;
  }
  if (state.view === "series") {
    el("series-view").classList.remove("hidden");
    await loadSeries();
    if (state.activeSeriesTitle) await openSeries(state.activeSeriesTitle, { updateRoute: false });
    return;
  }
  if (state.view === "people") {
    el("people-view").classList.remove("hidden");
    await loadPeople();
    return;
  }
  if (state.view === "user-profile") {
    el("user-profile-view").classList.remove("hidden");
    await loadUserProfile();
    return;
  }
  if (state.view === "settings") {
    el("settings-view").classList.remove("hidden");
    await loadSettings();
    return;
  }
  if (state.view === "dashboard") {
    el("dashboard-view").classList.remove("hidden");
    await loadDashboard();
    return;
  }
  el("library-view").classList.remove("hidden");
  await loadMedia();
}

function hideViews() {
  disconnectListObserver();
  [
    "dashboard-view",
    "library-view",
    "downloads-view",
    "catalog-view",
    "lists-view",
    "series-view",
    "people-view",
    "user-profile-view",
    "settings-view",
    "feedback-view",
    "movie-requests-view",
    "metrics-view",
    "notifications-view",
  ].forEach((id) => {
    el(id).classList.add("hidden");
  });
}

async function loadDashboard() {
  return withLoading("Loading dashboard", async () => {
    const dashboard = await api("/api/dashboard");
    const mediaStats = dashboard.stats.media || {};
    const storageStats = dashboard.stats.storage || {};
    el("dashboard-summary").innerHTML = `
      <div class="metric"><strong>${mediaStats.movie || 0}</strong><span>Movies</span><small>${formatBytes(storageStats.movie || 0)} stored</small></div>
      <div class="metric"><strong>${mediaStats.tv || 0}</strong><span>Episodes</span><small>${formatBytes(storageStats.tv || 0)} stored</small></div>
      <div class="metric"><strong>${mediaStats.music || 0}</strong><span>Tracks</span><small>${formatBytes(storageStats.music || 0)} stored</small></div>
      <div class="metric"><strong>${dashboard.stats.completed || 0}</strong><span>Completed</span></div>
    `;
    renderMediaList("continue-grid", "continue-empty", dashboard.resume_items || dashboard.continue_watching || []);
    renderMediaList("new-movies-grid", "new-movies-empty", dashboard.new_movies || []);
    renderMediaList("recent-grid", "recent-empty", dashboard.recently_watched || []);
    state.lists = dashboard.lists || [];
    renderDashboardLists(state.lists);
    state.currentPlayback = dashboard.now_playing || dashboard.current_playback || null;
    renderResumeSurfaces(state.currentPlayback);
    loadSidebarCounts().catch(() => {});
  });
}

function renderResumeSurfaces(item) {
  renderDashboardResume(item);
  renderSidebarResume(item);
  renderResumeBar(item);
}

function renderDashboardResume(item) {
  const section = el("resume-section");
  const card = el("resume-card");
  card.innerHTML = "";
  section.classList.toggle("hidden", !item);
  if (!item) return;
  card.appendChild(resumePanel(item, "dashboard"));
  icons();
}

function renderSidebarResume(item) {
  const button = el("sidebar-resume");
  button.classList.toggle("hidden", !item);
  if (!item) return;
  const label = `Resume ${displayTitle(item)}`;
  button.setAttribute("aria-label", label);
  button.setAttribute("title", label);
}

function renderResumeBar(item) {
  const bar = el("resume-bar");
  const visible = Boolean(item) && !state.playerOpen;
  bar.classList.toggle("hidden", !visible);
  el("app").classList.toggle("has-resume-bar", visible);
  bar.innerHTML = "";
  if (!visible) return;
  bar.appendChild(resumePanel(item, "bar"));
  icons();
}

function resumePanel(item, variant) {
  const panel = document.createElement("div");
  panel.className = `resume-panel ${variant === "bar" ? "resume-panel-bar" : "resume-panel-dashboard"}`;
  panel.innerHTML = `
    <div class="resume-art">
      ${item.id ? `<img src="/api/media/${item.id}/art" alt="" loading="lazy" onerror="this.remove();" />` : `<i data-lucide="circle-play"></i>`}
    </div>
    <div class="resume-copy">
      <span>${escapeHtml(resumeStatus(item))}</span>
      <strong>${escapeHtml(displayTitle(item))}</strong>
      <small>${escapeHtml(resumeMetaLine(item))}</small>
      ${resumeProgressMarkup(item)}
    </div>
    <div class="resume-actions">
      <button type="button" data-action="resume"><i data-lucide="play"></i><span>Resume</span></button>
      <button type="button" class="icon-button" data-action="stop" title="Stop" aria-label="Stop"><i data-lucide="x"></i></button>
    </div>
  `;
  panel.querySelector('[data-action="resume"]').addEventListener("click", resumeCurrentPlayback);
  panel.querySelector('[data-action="stop"]').addEventListener("click", stopCurrentPlayback);
  return panel;
}

function resumeStatus(item) {
  return item.playback_status === "paused" ? "Paused" : "Now playing";
}

function resumeMetaLine(item) {
  const parts = [];
  const position = Number(item.progress_seconds || 0);
  const duration = Number(item.progress_duration_seconds || item.duration_seconds || 0);
  if (position > 0) parts.push(`at ${formatDuration(position)}`);
  if (duration > 0) parts.push(`${formatDuration(duration)} total`);
  const meta = metaLine(item);
  if (meta) parts.push(meta);
  return parts.join(" · ");
}

function resumeProgressMarkup(item) {
  const position = Number(item.progress_seconds || 0);
  const duration = Number(item.progress_duration_seconds || item.duration_seconds || 0);
  if (!duration || !position) return "";
  const percent = Math.max(0, Math.min(100, (position / duration) * 100));
  return `<span class="resume-progress"><span style="width:${percent.toFixed(1)}%"></span></span>`;
}

function resumeCurrentPlayback() {
  if (!state.currentPlayback?.id) return;
  openPlayer(state.currentPlayback.id);
}

async function stopCurrentPlayback() {
  if (!state.currentPlayback?.id) return;
  await api(`/api/media/${state.currentPlayback.id}/progress`, {
    method: "PUT",
    body: JSON.stringify({
      position_seconds: Math.max(0, Number(state.currentPlayback.progress_seconds || 0)),
      duration_seconds: Number(state.currentPlayback.progress_duration_seconds || state.currentPlayback.duration_seconds || 0) || null,
      event: "stop",
      completed: false,
    }),
  });
  state.currentPlayback = null;
  renderResumeSurfaces(null);
  if (state.view === "dashboard") await loadDashboard();
}

function renderDashboardLists(lists) {
  const grid = el("dashboard-lists");
  grid.innerHTML = "";
  el("dashboard-lists-empty").classList.toggle("hidden", lists.length > 0);
  for (const list of lists) {
    const section = document.createElement("section");
    section.className = "list-summary";
    section.tabIndex = 0;
    section.setAttribute("role", "button");
    section.innerHTML = `
      <div class="list-summary-heading">
        <div>
          <h4>${escapeHtml(list.name)}</h4>
          <small>${list.item_count || 0} ${Number(list.item_count) === 1 ? "item" : "items"}</small>
        </div>
        <i data-lucide="${listIcon(list)}"></i>
      </div>
      <div class="list-preview"></div>
    `;
    const preview = section.querySelector(".list-preview");
    for (const item of list.items || []) {
      preview.appendChild(listPreviewItem(item));
    }
    if (!(list.items || []).length) {
      preview.innerHTML = '<span class="muted">No items yet</span>';
    }
    section.addEventListener("click", (event) => {
      if (event.target instanceof Element && event.target.closest(".list-preview-item")) return;
      showListsPage(list.id);
    });
    section.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      showListsPage(list.id);
    });
    grid.appendChild(section);
  }
  icons();
}

function listPreviewItem(item) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "list-preview-item";
  if (item.item_type === "series") {
    const series = item.series || {};
    button.innerHTML = `
      <span class="list-preview-art"><i data-lucide="tv"></i></span>
      <span>
        <strong>${escapeHtml(series.show_title || "Series")}</strong>
        <small>${escapeHtml(seriesMetaLine(series))}</small>
      </span>
    `;
    button.addEventListener("click", () => showSeriesDetail(series.show_title));
    return button;
  }
  const media = item.media || {};
  button.innerHTML = `
    <span class="list-preview-art">${media.id ? `<img src="/api/media/${media.id}/art" alt="" loading="lazy" onerror="this.remove();" />` : `<i data-lucide="file-video"></i>`}</span>
    <span>
      <strong>${escapeHtml(displayTitle(media))}</strong>
      <small>${escapeHtml(metaLine(media))}</small>
    </span>
  `;
  button.addEventListener("click", () => {
    if (media.id) openMediaItem(media);
  });
  return button;
}

async function createDashboardList(event) {
  event.preventDefault();
  const input = el("dashboard-list-name");
  const name = input.value.trim();
  if (!name) return;
  try {
    await createList(name, "custom");
    input.value = "";
    await loadDashboard();
    await loadNotifications({ silent: true });
  } catch (error) {
    el("status-line").textContent = error.message;
  }
}

async function createList(name, kind = "custom") {
  const list = await api("/api/lists", {
    method: "POST",
    body: JSON.stringify({ name, kind }),
  });
  showToast("List created", `${list.name} · ${listKindLabel(list.kind)}`);
  await loadSidebarCounts();
  return list;
}

async function createListFromListsPage(event) {
  event.preventDefault();
  const nameInput = el("lists-page-name");
  const kindInput = el("lists-page-kind");
  const name = nameInput.value.trim();
  if (!name) return;
  try {
    const list = await createList(name, kindInput.value);
    nameInput.value = "";
    state.activeListId = list.id;
    updateRoute();
    await loadListsPage();
    await loadNotifications({ silent: true });
  } catch (error) {
    showToast("List creation failed", error.message, 8000);
  }
}

async function showListsPage(listId = null) {
  const listsNav = document.querySelector('.nav[data-view="lists"]');
  if (listsNav) activateNav(listsNav);
  state.view = "lists";
  state.kind = "all";
  state.filters = {};
  state.query = "";
  state.activeListId = listId;
  clearHeaderSearch();
  el("view-title").textContent = "Lists";
  updateRoute();
  await loadCurrentView();
}

async function loadListsPage() {
  return withLoading("Loading lists", async () => {
    await loadLists();
    if (!state.activeListId && state.lists.length) state.activeListId = state.lists[0].id;
    const selectedDetail = state.activeListId ? await loadPlaylistDetail(state.activeListId) : null;
    renderListsPage(selectedDetail);
  });
}

function renderListsPage(selectedDetail = null) {
  const grid = el("lists-page-grid");
  grid.innerHTML = "";
  el("lists-page-empty").classList.toggle("hidden", state.lists.length > 0);
  if (!state.activeListId && state.lists.length) state.activeListId = state.lists[0].id;
  for (const list of state.lists) {
    grid.appendChild(listPageCard(list));
  }
  const selected = selectedDetail || state.lists.find((list) => Number(list.id) === Number(state.activeListId));
  renderListPageDetail(selected || null);
  icons();
}

function listPageCard(list) {
  const card = document.createElement("article");
  card.className = `list-summary list-page-card ${Number(list.id) === Number(state.activeListId) ? "active" : ""}`;
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.innerHTML = `
    <div class="list-summary-heading">
      <div>
        <h4>${escapeHtml(list.name)}</h4>
        <small>${escapeHtml(listKindLabel(list.kind))} · ${escapeHtml(pluralize(list.item_count || 0, "item"))}</small>
      </div>
      <i data-lucide="${listIcon(list)}"></i>
    </div>
    <div class="list-preview"></div>
  `;
  const preview = card.querySelector(".list-preview");
  for (const item of (list.items || []).slice(0, 4)) {
    preview.appendChild(listPreviewItem(item));
  }
  if (!(list.items || []).length) preview.innerHTML = '<span class="muted">No items yet</span>';
  const select = () => {
    state.activeListId = list.id;
    updateRoute();
    loadListsPage().catch((error) => {
      showToast("List failed to load", error.message, 8000);
    });
  };
  card.addEventListener("click", (event) => {
    if (event.target instanceof Element && event.target.closest(".list-preview-item")) return;
    select();
  });
  card.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    select();
  });
  return card;
}

function renderListPageDetail(list) {
  const detail = el("lists-page-detail");
  detail.classList.toggle("hidden", !list);
  detail.innerHTML = "";
  if (!list) return;
  const canDelete = !isDefaultList(list);
  detail.innerHTML = `
    <div class="collection-detail-hero">
      <div class="collection-art"><i data-lucide="${listIcon(list)}"></i></div>
      <div class="collection-copy">
        <span>${escapeHtml(listKindLabel(list.kind))}</span>
        <h3>${escapeHtml(list.name)}</h3>
        <p>${escapeHtml(pluralize(list.item_count || 0, "item"))}</p>
        ${canDelete ? `
          <div class="collection-actions">
            <button type="button" class="danger-button" data-action="delete-list" title="Delete list">
              <i data-lucide="trash-2"></i><span>Delete</span>
            </button>
          </div>
        ` : ""}
      </div>
    </div>
    <div class="member-list list-member-list"></div>
  `;
  if (canDelete) {
    detail.querySelector('[data-action="delete-list"]').addEventListener("click", () => deleteList(list));
  }
  const memberList = detail.querySelector(".member-list");
  if (!(list.items || []).length) {
    memberList.innerHTML = '<div class="muted-row">No items in this list yet.</div>';
    return;
  }
  const queueItems = (list.items || []).map((item) => item.media).filter((media) => media?.id);
  for (const item of list.items || []) {
    memberList.appendChild(listDetailRow(list, item, queueItems));
  }
}

function listDetailRow(list, item, queueItems = []) {
  const row = document.createElement("div");
  row.className = "member-row list-detail-row";
  const isSeries = item.item_type === "series";
  const series = item.series || {};
  const media = item.media || {};
  const title = isSeries ? series.show_title || "Series" : displayTitle(media);
  const subtitle = isSeries ? seriesMetaLine(series) : metaLine(media);
  row.innerHTML = `
    <span class="list-preview-art">${isSeries ? '<i data-lucide="tv"></i>' : media.id ? `<img src="/api/media/${media.id}/art" alt="" loading="lazy" onerror="this.remove();" />` : '<i data-lucide="file-video"></i>'}</span>
    <span class="member-copy">
      <strong>${escapeHtml(title)}</strong>
      <small>${escapeHtml(subtitle)}</small>
    </span>
    <span class="member-actions">
      <button type="button" class="icon-button" data-action="open" title="Open" aria-label="Open ${escapeHtml(title)}"><i data-lucide="external-link"></i></button>
      <button type="button" class="icon-button danger-button" data-action="remove" title="Remove from list" aria-label="Remove ${escapeHtml(title)} from ${escapeHtml(list.name)}"><i data-lucide="list-x"></i></button>
    </span>
  `;
  row.querySelector('[data-action="open"]').addEventListener("click", () => {
    if (isSeries) showSeriesDetail(series.show_title);
    else if (media.id && media.kind === "music") {
      const tracks = musicTracks(queueItems);
      const index = Math.max(0, tracks.findIndex((track) => Number(track.id) === Number(media.id)));
      startMusicQueue(tracks.length ? tracks : [media], index, false, list.name);
    } else if (media.id) {
      const videos = playbackQueueItems(queueItems);
      openMediaItem(media, {
        queueItems: videos.length ? videos : [media],
        queueIndex: Math.max(0, videos.findIndex((video) => Number(video.id) === Number(media.id))),
        queueSource: list.name,
      });
    }
  });
  row.querySelector('[data-action="remove"]').addEventListener("click", () => removeListItem(list.id, item.id));
  return row;
}

function aiRecommendationKindMeta(mediaKind = "movie") {
  if (mediaKind === "music") {
    return {
      title: "AI music recommendation",
      subtitle: "Using music taste, listening history, lists, and available tracks",
      tileText: "Music only",
      loadingDetail: "Reading your music taste, listening history, lists, and library tracks.",
    };
  }
  if (mediaKind === "series") {
    return {
      title: "AI series recommendation",
      subtitle: "Using movie taste, watched titles, lists, and available series",
      tileText: "Series only",
      loadingDetail: "Reading your taste, watched titles, lists, and available series.",
    };
  }
  return {
    title: "AI movie recommendation",
    subtitle: "Using movie taste, watched titles, lists, and available movies",
    tileText: "Movies only",
    loadingDetail: "Reading your taste, watched titles, lists, and available movies.",
  };
}

function openAiRecommendDialog(mediaKind = "movie") {
  const meta = aiRecommendationKindMeta(mediaKind);
  state.aiRecommendation = {
    listId: null,
    mediaKind,
    item: null,
    excludeIds: [],
  };
  el("ai-recommend-title").textContent = meta.title;
  el("ai-recommend-subtitle").textContent = meta.subtitle;
  el("ai-recommend-guidance").value = "";
  renderAiRecommendationLoading("Looking for a recommendation", meta.loadingDetail);
  el("ai-recommend-status").textContent = "";
  updateAiRecommendationControls(true);
  el("ai-recommend-dialog").showModal();
  updateOverlayScrollLock();
  requestAiRecommendation();
}

function updateAiRecommendationControls(isBusy = false) {
  const hasItem = Boolean(state.aiRecommendation.item?.id);
  el("ai-recommend-refine").disabled = isBusy;
  el("ai-recommend-next").disabled = isBusy || !hasItem;
  el("ai-recommend-watched").disabled = isBusy || !hasItem;
  el("ai-recommend-open").disabled = isBusy || !hasItem;
}

function renderAiRecommendationLoading(
  title = "Looking for a recommendation",
  detail = "Reading your watched titles, ratings, lists, and library candidates.",
) {
  el("ai-recommend-result").innerHTML = `
    <div class="ai-recommend-loading">
      <span class="ai-recommend-loading-icon"><i data-lucide="loader-circle"></i></span>
      <span>
        <strong>${escapeHtml(title)}</strong>
        <small>${escapeHtml(detail)}</small>
      </span>
      <span class="ai-recommend-loading-dots" aria-hidden="true"><span></span><span></span><span></span></span>
    </div>
  `;
  icons();
}

async function requestAiRecommendation(options = {}) {
  const meta = aiRecommendationKindMeta(state.aiRecommendation.mediaKind);
  const {
    excludeCurrent = false,
    statusLabel = "Thinking...",
    loadingTitle = "Looking for a recommendation",
    loadingDetail = meta.loadingDetail,
  } = options;
  updateAiRecommendationControls(true);
  el("ai-recommend-status").textContent = statusLabel;
  renderAiRecommendationLoading(loadingTitle, loadingDetail);
  if (excludeCurrent && state.aiRecommendation.item?.id) {
    state.aiRecommendation.excludeIds = [...new Set([...state.aiRecommendation.excludeIds, state.aiRecommendation.item.id])];
  }
  try {
    const result = await api("/api/ai/recommendations", {
      method: "POST",
      body: JSON.stringify({
        list_id: state.aiRecommendation.listId,
        media_kind: state.aiRecommendation.mediaKind,
        guidance: el("ai-recommend-guidance").value.trim() || null,
        exclude_media_ids: state.aiRecommendation.excludeIds,
      }),
    });
    state.aiRecommendation.item = result.item;
    renderAiRecommendation(result);
    el("ai-recommend-status").textContent = result.source === "local_fallback" ? "AI fallback used" : "Recommendation ready";
  } catch (error) {
    state.aiRecommendation.item = null;
    renderAiRecommendationError(error);
    el("ai-recommend-status").textContent = error.status === 503 ? "AI unavailable" : "Could not recommend";
  } finally {
    updateAiRecommendationControls(false);
    icons();
  }
}

async function markAiRecommendationWatched() {
  const item = state.aiRecommendation.item;
  if (!item?.id) return;
  updateAiRecommendationControls(true);
  el("ai-recommend-status").textContent = "Marking watched...";
  try {
    await api(`/api/media/${item.id}/preference`, {
      method: "PUT",
      body: JSON.stringify({ seen: true }),
    });
    state.aiRecommendation.excludeIds = [...new Set([...state.aiRecommendation.excludeIds, item.id])];
    await requestAiRecommendation({
      statusLabel: "Finding next...",
      loadingTitle: "Finding another recommendation",
      loadingDetail: "Marked as watched. Looking for the next title.",
    });
  } catch (error) {
    el("ai-recommend-status").textContent = "Could not mark watched";
    showToast("Could not mark watched", error.message);
    updateAiRecommendationControls(false);
  }
}

function renderAiRecommendationError(error) {
  const message = error?.message || "Could not recommend.";
  const hint = error?.status === 503
    ? "Check AI_API_URL, AI_API_KEY, and AI_API_MODEL in the deployment environment."
    : "Try again, or adjust the recommendation guidance.";
  el("ai-recommend-result").innerHTML = `
    <div class="ai-recommend-warning">
      <i data-lucide="triangle-alert"></i>
      <span>
        <strong>AI recommendation failed</strong>
        <small>${escapeHtml(message)}</small>
        <small>${escapeHtml(hint)}</small>
      </span>
    </div>
  `;
}

function renderAiRecommendation(result) {
  const item = result.item || {};
  const aiError = result.source === "local_fallback" && result.ai_error ? String(result.ai_error) : "";
  el("ai-recommend-result").innerHTML = `
    <article class="ai-recommend-card">
      <span class="list-preview-art">${item.id ? `<img src="/api/media/${item.id}/art" alt="" loading="lazy" onerror="this.remove();" />` : '<i data-lucide="film"></i>'}</span>
      <span class="member-copy">
        <strong>${escapeHtml(displayTitle(item) || "Library title")}</strong>
        <small>${escapeHtml(metaLine(item))}</small>
      </span>
      ${aiError ? `
        <div class="ai-recommend-warning">
          <i data-lucide="triangle-alert"></i>
          <span>
            <strong>AI request failed</strong>
            <small>${escapeHtml(aiError)}</small>
          </span>
        </div>
      ` : ""}
      <p>${escapeHtml(result.reason || "Recommended from your library.")}</p>
      <small>${escapeHtml(result.question || "Does this title work, or should I adjust the recommendation?")}</small>
    </article>
  `;
}

function aiListKindMeta(mediaKind = "music") {
  if (mediaKind === "movie") {
    return {
      title: "AI movie list",
      subtitle: "Describe a movie mood, theme, era, or marathon idea",
      loadingDetail: "Reading your movie taste, watched titles, lists, and library movies.",
    };
  }
  if (mediaKind === "series") {
    return {
      title: "AI series list",
      subtitle: "Describe the kind of shows you want grouped together",
      loadingDetail: "Reading your taste, watched titles, lists, and available series.",
    };
  }
  return {
    title: "AI music playlist",
    subtitle: "Describe a mood, activity, genre, artist blend, or energy curve",
    loadingDetail: "Reading your music taste, listening history, lists, and library tracks.",
  };
}

function openAiListDialog(mediaKind = "music", options = {}) {
  const meta = aiListKindMeta(mediaKind);
  state.aiList = {
    mediaKind,
    temporary: options.temporary ?? mediaKind === "music",
    draft: null,
  };
  el("ai-list-title").textContent = meta.title;
  el("ai-list-subtitle").textContent = meta.subtitle;
  el("ai-list-idea").value = "";
  el("ai-list-status").textContent = "";
  el("ai-list-temporary").checked = state.aiList.temporary;
  el("ai-list-temporary-row").classList.toggle("hidden", mediaKind !== "music");
  renderAiListEmpty();
  updateAiListControls(false);
  const dialog = el("ai-list-dialog");
  if (!dialog.open) dialog.showModal();
  updateOverlayScrollLock();
  icons();
  window.setTimeout(() => el("ai-list-idea").focus(), 80);
}

function updateAiListControls(isBusy = false) {
  const hasDraft = Boolean(state.aiList.draft?.media_ids?.length);
  const generateButton = el("ai-list-generate");
  const createButton = el("ai-list-create");
  generateButton.disabled = isBusy;
  createButton.disabled = isBusy || !hasDraft;
  el("ai-list-temporary").disabled = isBusy;
  generateButton.querySelector("span").textContent = hasDraft ? "Refine" : "Generate";
  createButton.querySelector("span").textContent = state.aiList.temporary ? "Use temporary" : "Create playlist";
}

function renderAiListEmpty() {
  el("ai-list-result").innerHTML = `
    <div class="ai-list-empty">
      <i data-lucide="sparkles"></i>
      <span>
        <strong>Describe the list you want</strong>
        <small>AI will draft an ordered list from titles already in your library.</small>
      </span>
    </div>
  `;
  icons();
}

function renderAiListLoading(title = "Building playlist", detail = "Reading your library and shaping a draft.") {
  el("ai-list-result").innerHTML = `
    <div class="ai-recommend-loading">
      <span class="ai-recommend-loading-icon"><i data-lucide="loader-circle"></i></span>
      <span>
        <strong>${escapeHtml(title)}</strong>
        <small>${escapeHtml(detail)}</small>
      </span>
      <span class="ai-recommend-loading-dots" aria-hidden="true"><span></span><span></span><span></span></span>
    </div>
  `;
  icons();
}

async function requestAiListDraft() {
  const idea = el("ai-list-idea").value.trim();
  if (!idea && !state.aiList.draft) {
    el("ai-list-status").textContent = "Add an idea first";
    el("ai-list-idea").focus();
    return;
  }
  const meta = aiListKindMeta(state.aiList.mediaKind);
  state.aiList.temporary = el("ai-list-temporary").checked;
  updateAiListControls(true);
  el("ai-list-status").textContent = state.aiList.draft ? "Refining..." : "Generating...";
  renderAiListLoading(state.aiList.draft ? "Refining playlist" : "Building playlist", meta.loadingDetail);
  try {
    const result = await api("/api/ai/lists/draft", {
      method: "POST",
      body: JSON.stringify({
        media_kind: state.aiList.mediaKind,
        idea: idea || null,
        guidance: state.aiList.draft ? idea || null : null,
        temporary: state.aiList.temporary,
        previous_media_ids: state.aiList.draft?.media_ids || [],
      }),
    });
    state.aiList.draft = result;
    renderAiListDraft(result);
    el("ai-list-status").textContent = result.source === "local_fallback" ? "AI fallback used" : "Draft ready";
  } catch (error) {
    state.aiList.draft = null;
    renderAiListError(error);
    el("ai-list-status").textContent = error.status === 503 ? "AI unavailable" : "Could not create list";
  } finally {
    updateAiListControls(false);
    icons();
  }
}

function renderAiListDraft(draft) {
  const items = draft.items || [];
  const aiError = draft.source === "local_fallback" && draft.ai_error ? String(draft.ai_error) : "";
  el("ai-list-result").innerHTML = `
    <article class="ai-list-draft">
      <div class="ai-list-draft-heading">
        <span class="ai-list-draft-icon"><i data-lucide="${draft.media_kind === "music" ? "headphones" : "list"}"></i></span>
        <span>
          <strong>${escapeHtml(draft.name || "AI playlist")}</strong>
          <small>${escapeHtml(draft.description || `${items.length} selected`)}</small>
        </span>
        ${draft.temporary ? '<span class="ai-list-badge">Temporary</span>' : ""}
      </div>
      ${aiError ? `
        <div class="ai-recommend-warning">
          <i data-lucide="triangle-alert"></i>
          <span>
            <strong>AI request failed</strong>
            <small>${escapeHtml(aiError)}</small>
          </span>
        </div>
      ` : ""}
      <div class="ai-list-items">
        ${items.map((item, index) => `
          <div class="ai-list-item">
            <span>${index + 1}</span>
            <span class="list-preview-art">${item.id ? `<img src="/api/media/${item.id}/art" alt="" loading="lazy" onerror="this.remove();" />` : '<i data-lucide="disc-3"></i>'}</span>
            <span>
              <strong>${escapeHtml(displayTitle(item) || "Library item")}</strong>
              <small>${escapeHtml(metaLine(item))}</small>
            </span>
          </div>
        `).join("")}
      </div>
    </article>
  `;
}

function renderAiListError(error) {
  const message = error?.message || "Could not create a list.";
  const hint = error?.status === 503
    ? "Check AI_API_URL, AI_API_KEY, and AI_API_MODEL in the deployment environment."
    : "Try a narrower idea or generate again.";
  el("ai-list-result").innerHTML = `
    <div class="ai-recommend-warning">
      <i data-lucide="triangle-alert"></i>
      <span>
        <strong>AI list creation failed</strong>
        <small>${escapeHtml(message)}</small>
        <small>${escapeHtml(hint)}</small>
      </span>
    </div>
  `;
}

async function createAiListFromDraft() {
  const draft = state.aiList.draft;
  if (!draft?.media_ids?.length) return;
  state.aiList.temporary = el("ai-list-temporary").checked;
  updateAiListControls(true);
  el("ai-list-status").textContent = "Creating playlist...";
  try {
    const list = await api("/api/ai/lists/commit", {
      method: "POST",
      body: JSON.stringify({
        name: draft.name || "AI playlist",
        media_kind: state.aiList.mediaKind,
        media_ids: draft.media_ids,
        temporary: state.aiList.temporary,
      }),
    });
    showToast(list.is_temporary ? "Temporary playlist ready" : "Playlist created", `${list.name} · ${pluralize(list.item_count || 0, "item")}`);
    el("ai-list-dialog").close();
    await loadSidebarCounts();
    await loadNotifications({ silent: true });
    if (state.view === "library" && state.kind === "music") await loadMusicAlbums();
    else if (state.view === "lists") await loadListsPage();
    else await loadLists();
  } catch (error) {
    el("ai-list-status").textContent = "Could not create playlist";
    showToast("Playlist creation failed", error.message, 8000);
  } finally {
    updateAiListControls(false);
  }
}

async function removeListItem(listId, itemId) {
  const result = await api(`/api/lists/${listId}/items/${itemId}`, { method: "DELETE" });
  showToast(listMutationTitle("Removed", result.list), listMutationDetail(result.item));
  await refreshListsAfterMutation();
  await loadSidebarCounts();
  await loadNotifications({ silent: true });
}

async function deleteList(list) {
  if (!list || isDefaultList(list)) return;
  const confirmed = window.confirm(`Delete "${list.name}"? Items are removed from this list only.`);
  if (!confirmed) return;
  await api(`/api/lists/${list.id}`, { method: "DELETE" });
  showToast("List deleted", list.name);
  if (Number(state.activeListId) === Number(list.id)) state.activeListId = null;
  await refreshListsAfterMutation();
  updateRoute({ replace: true });
  await loadSidebarCounts();
  await loadNotifications({ silent: true });
}

async function loadLists() {
  const data = await api("/api/lists");
  state.lists = data.items || [];
  return state.lists;
}

function listIcon(list) {
  if (list.kind === "watching") return "clapperboard";
  if (list.kind === "listening") return "headphones";
  return "list";
}

function listKindLabel(kind) {
  return {
    watching: "Watching list",
    listening: "Listening list",
    custom: "Custom list",
  }[kind] || "List";
}

function listMutationTitle(action, list) {
  const listName = list?.name || "list";
  return `${action} ${action === "Added" ? "to" : "from"} ${listName}`;
}

function listMutationDetail(item, fallback = {}) {
  const isSeries = item?.item_type === "series" || fallback.item_type === "series";
  if (isSeries) {
    const series = item?.series || fallback;
    const subtitle = item?.series ? seriesMetaLine(series) : fallback.subtitle;
    return [series.show_title || fallback.title, subtitle].filter(Boolean).join(" · ");
  }
  const media = item?.media || fallback;
  return [displayTitle(media) || fallback.title, item?.media ? metaLine(media) : fallback.subtitle].filter(Boolean).join(" · ");
}

function isDefaultList(list) {
  return Boolean(list && ((list.name === "Watching" && list.kind === "watching") || (list.name === "Listening" && list.kind === "listening")));
}

async function openListDialog(payload) {
  state.pendingListItem = payload;
  el("list-dialog-title").textContent = "Manage lists";
  el("list-dialog-subtitle").textContent = `${payload.title}${payload.subtitle ? ` · ${payload.subtitle}` : ""}`;
  el("list-dialog-status").textContent = "";
  el("list-name").value = "";
  el("list-kind").value = suggestedListKind(payload);
  await Promise.all([loadLists(), loadListMemberships(payload)]);
  renderListOptions();
  const dialog = el("list-dialog");
  if (!dialog.open) {
    try {
      dialog.showModal();
    } catch (_) {
      dialog.show();
    }
  }
  updateOverlayScrollLock();
  icons();
}

async function loadListMemberships(payload) {
  const params = new URLSearchParams({ item_type: payload.item_type });
  if (payload.item_type === "series") params.set("show_title", payload.show_title);
  else params.set("media_id", String(payload.media_id));
  const data = await api(`/api/lists/memberships?${params}`);
  state.listMemberships = new Map((data.items || []).map((item) => [Number(item.list_id), item]));
  return state.listMemberships;
}

function renderListOptions() {
  const container = el("list-options");
  container.innerHTML = "";
  if (!state.lists.length) {
    container.innerHTML = '<div class="muted-row">No lists yet. Create one below.</div>';
    return;
  }
  const payload = state.pendingListItem;
  const sortedLists = [...state.lists].sort((a, b) => {
    const aCurrent = state.listMemberships.has(Number(a.id)) ? 0 : 1;
    const bCurrent = state.listMemberships.has(Number(b.id)) ? 0 : 1;
    const aRecommended = isRecommendedList(a, payload) ? 0 : 1;
    const bRecommended = isRecommendedList(b, payload) ? 0 : 1;
    return aCurrent - bCurrent || aRecommended - bRecommended || a.name.localeCompare(b.name);
  });
  for (const list of sortedLists) {
    const membership = state.listMemberships.get(Number(list.id));
    const current = Boolean(membership);
    const recommended = isRecommendedList(list, payload);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "list-option";
    if (recommended) button.classList.add("recommended");
    if (current) button.classList.add("current");
    button.innerHTML = `
      <i data-lucide="${listIcon(list)}"></i>
      <span>
        <strong>${escapeHtml(list.name)}</strong>
        <small>${escapeHtml(listOptionMeta(list, current, recommended))}</small>
      </span>
      <span class="list-option-action">
        <i data-lucide="${current ? "list-x" : "list-plus"}"></i>
        <small>${current ? "Remove" : "Add"}</small>
      </span>
    `;
    button.addEventListener("click", () => {
      if (current) removePendingItemFromList(list.id, membership.item_id, button);
      else addPendingItemToList(list.id, button);
    });
    container.appendChild(button);
  }
  icons();
}

function listOptionMeta(list, current, recommended) {
  const parts = [listKindLabel(list.kind), pluralize(list.item_count || 0, "item")];
  if (current) parts.push("already added");
  if (recommended) parts.push("recommended");
  return parts.join(" · ");
}

function isRecommendedList(list, payload) {
  if (!list || !payload) return false;
  if (payload.kind === "music") return list.kind === "listening";
  if (["movie", "tv", "video", "series"].includes(payload.kind)) return list.kind === "watching";
  return false;
}

function suggestedListKind(payload) {
  return payload?.kind === "music" ? "listening" : ["movie", "tv", "video", "series"].includes(payload?.kind) ? "watching" : "custom";
}

async function addPendingItemToList(listId, button = null) {
  const payload = state.pendingListItem;
  if (!payload) return;
  const body = payload.item_type === "series"
    ? { item_type: "series", show_title: payload.show_title }
    : { item_type: "media", media_id: payload.media_id };
  if (button) button.disabled = true;
  el("list-dialog-status").textContent = "Saving...";
  try {
    const result = await api(`/api/lists/${listId}/items`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    el("list-dialog-status").textContent = "Added";
    showToast(listMutationTitle("Added", result.list), listMutationDetail(result.item, payload));
    await refreshListsAfterMutation();
    await loadListMemberships(payload);
    renderListOptions();
    await loadSidebarCounts();
    await loadNotifications({ silent: true });
  } catch (error) {
    if (button) button.disabled = false;
    el("list-dialog-status").textContent = error.message;
    return;
  } finally {
    if (button) button.disabled = false;
  }
  icons();
}

async function removePendingItemFromList(listId, itemId, button = null) {
  const payload = state.pendingListItem;
  if (!payload || !itemId) return;
  if (button) button.disabled = true;
  el("list-dialog-status").textContent = "Removing...";
  try {
    const result = await api(`/api/lists/${listId}/items/${itemId}`, { method: "DELETE" });
    el("list-dialog-status").textContent = "Removed";
    showToast(listMutationTitle("Removed", result.list), listMutationDetail(result.item, payload));
    await refreshListsAfterMutation();
    await loadListMemberships(payload);
    renderListOptions();
    await loadSidebarCounts();
    await loadNotifications({ silent: true });
  } catch (error) {
    el("list-dialog-status").textContent = error.message;
  } finally {
    if (button) button.disabled = false;
  }
  icons();
}

async function createListFromDialog(event) {
  event.preventDefault();
  const input = el("list-name");
  const name = input.value.trim();
  if (!name) return;
  el("list-dialog-status").textContent = "Creating...";
  try {
    const list = await createList(name, el("list-kind").value);
    input.value = "";
    await loadLists();
    renderListOptions();
    await addPendingItemToList(list.id);
    await loadNotifications({ silent: true });
  } catch (error) {
    el("list-dialog-status").textContent = error.message;
  }
}

async function openRecommendDialog(payload) {
  state.pendingRecommendation = payload;
  state.recommendFriendQuery = "";
  state.recommendSelections = new Set();
  el("recommend-dialog-title").textContent = "Recommend";
  el("recommend-dialog-subtitle").textContent = `${payload.title}${payload.subtitle ? ` · ${payload.subtitle}` : ""}`;
  el("recommend-dialog-status").textContent = "";
  el("recommend-message").value = "";
  el("recommend-search").value = "";
  await loadFriends();
  renderRecommendFriends();
  const dialog = el("recommend-dialog");
  if (!dialog.open) {
    try {
      dialog.showModal();
    } catch (_) {
      dialog.show();
    }
  }
  updateOverlayScrollLock();
  icons();
}

async function loadFriends() {
  const data = await api("/api/friends");
  state.friends = data.accepted || [];
  return state.friends;
}

function renderRecommendFriends() {
  const container = el("recommend-friends");
  container.innerHTML = "";
  if (!state.friends.length) {
    container.innerHTML = '<div class="muted-row">Add friends before sending recommendations.</div>';
    updateRecommendSendState();
    return;
  }
  const query = state.recommendFriendQuery.trim().toLowerCase();
  const friends = state.friends.filter((friendship) => {
    const username = friendship.user?.username || "";
    return !query || username.toLowerCase().includes(query);
  });
  if (!friends.length) {
    container.innerHTML = '<div class="muted-row">No friends match that search.</div>';
    updateRecommendSendState();
    return;
  }
  for (const friendship of friends) {
    const friend = friendship.user || {};
    const selected = state.recommendSelections.has(Number(friend.id));
    const button = document.createElement("button");
    button.type = "button";
    button.className = "list-option";
    if (selected) button.classList.add("current");
    button.innerHTML = `
      <i data-lucide="${selected ? "check" : "user-round"}"></i>
      <span>
        <strong>${escapeHtml(friend.username || "Friend")}</strong>
        <small>${selected ? "Selected" : "Click to select"}</small>
      </span>
    `;
    button.addEventListener("click", () => toggleRecommendFriend(friend.id));
    container.appendChild(button);
  }
  updateRecommendSendState();
  icons();
}

function toggleRecommendFriend(userId) {
  const id = Number(userId);
  if (!id) return;
  if (state.recommendSelections.has(id)) state.recommendSelections.delete(id);
  else state.recommendSelections.add(id);
  renderRecommendFriends();
}

function updateRecommendSendState() {
  const count = state.recommendSelections.size;
  el("recommend-selection-summary").textContent = count ? `${pluralize(count, "recipient")} selected.` : "No recipients selected.";
  el("send-recommendations").disabled = count <= 0;
}

function recommendationBody() {
  const payload = state.pendingRecommendation;
  const body = {
    item_type: payload.item_type,
    message: el("recommend-message").value || null,
  };
  if (payload.item_type === "series") {
    body.show_title = payload.show_title;
  } else {
    body.media_id = payload.media_id;
  }
  return body;
}

async function sendRecommendation(userId) {
  return api(`/api/users/${userId}/recommendations`, {
    method: "POST",
    body: JSON.stringify(recommendationBody()),
  });
}

async function sendSelectedRecommendations() {
  const payload = state.pendingRecommendation;
  if (!payload) return;
  const recipients = Array.from(state.recommendSelections);
  if (!recipients.length) {
    el("recommend-dialog-status").textContent = "Select at least one friend.";
    return;
  }
  el("send-recommendations").disabled = true;
  document.querySelectorAll("#recommend-friends .list-option").forEach((button) => {
    button.disabled = true;
  });
  el("recommend-dialog-status").textContent = `Sending to ${pluralize(recipients.length, "friend")}...`;
  const failures = [];
  for (const userId of recipients) {
    try {
      await sendRecommendation(userId);
    } catch (error) {
      failures.push(error.message);
    }
  }
  if (failures.length) {
    el("recommend-dialog-status").textContent = failures.join("; ");
    renderRecommendFriends();
    return;
  }
  el("recommend-dialog-status").textContent = "Sent";
  showToast("Recommendations sent", `${pluralize(recipients.length, "friend")} notified`);
  await loadNotifications({ silent: true });
  if (state.view === "people") await loadPeople();
  el("recommend-dialog").close();
  icons();
}

async function refreshListsAfterMutation() {
  if (state.view === "dashboard") {
    await loadDashboard();
  } else if (state.view === "lists") {
    await loadListsPage();
  } else if (state.view === "library" && state.kind === "music") {
    await loadLists();
    renderMusicPlaylists(state.lists.filter((list) => list.kind === "listening"));
  } else {
    await loadLists();
  }
}

async function loadPeople() {
  return withLoading("Loading people", async () => {
    const [users, friends, recommendations, activity] = await Promise.all([
      fetchPeopleUsers(),
      api("/api/friends"),
      api("/api/recommendations"),
      api("/api/friends/activity"),
    ]);
    state.friends = friends.accepted || [];
    renderUsers(users);
    renderRecommendations(recommendations.incoming || []);
    renderFriendActivity(activity.items || []);
  });
}

function fetchPeopleUsers() {
  const params = new URLSearchParams({ limit: "5" });
  const query = state.peopleQuery || el("people-search")?.value.trim() || "";
  if (query) params.set("q", query);
  return api(`/api/users?${params}`);
}

async function loadPeopleUsers() {
  if (state.view !== "people") return;
  try {
    renderUsers(await fetchPeopleUsers());
  } catch (error) {
    el("users-summary").textContent = error.message;
  }
}

function renderUsers(data) {
  const users = data.items || [];
  const total = Number(data.total || users.length);
  const query = data.query || "";
  const container = el("users-list");
  container.innerHTML = "";
  el("users-empty").classList.toggle("hidden", users.length > 0);
  if (query) {
    el("users-summary").textContent = `${pluralize(total, "matching user")} found. Showing ${Math.min(users.length, total)}.`;
  } else {
    el("users-summary").textContent = total > users.length ? `Showing ${users.length} newest of ${total}.` : `${pluralize(total, "user")} available.`;
  }
  for (const user of users) {
    const row = socialRow(user.username, friendshipStatusLine(user), "user-round", user);
    makeSocialRowClickable(row, () => showUserProfile(user.id), `Open ${user.username}'s profile`);
    const actions = row.querySelector(".social-actions");
    actions.appendChild(friendshipActionButton(user));
    if (user.friendship_status === "incoming") {
      const decline = document.createElement("button");
      decline.type = "button";
      decline.className = "icon-button";
      decline.title = "Decline";
      decline.setAttribute("aria-label", `Decline ${user.username}`);
      decline.innerHTML = '<i data-lucide="x"></i>';
      decline.addEventListener("click", () => updateFriendship(user.friendship_id, "decline"));
      actions.appendChild(decline);
    }
    container.appendChild(row);
  }
  icons();
}

function friendshipStatusLine(user) {
  return {
    self: "You",
    friends: "Friend",
    incoming: "Sent you a friend request",
    outgoing: "Friend request pending",
    none: "Available to add",
  }[user.friendship_status] || "Available to add";
}

function friendshipActionButton(user) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "social-action";
  if (user.friendship_status === "self") {
    button.disabled = true;
    button.innerHTML = '<i data-lucide="user"></i><span>You</span>';
  } else if (user.friendship_status === "friends") {
    button.disabled = true;
    button.innerHTML = '<i data-lucide="check"></i><span>Friend</span>';
  } else if (user.friendship_status === "incoming") {
    button.innerHTML = '<i data-lucide="user-check"></i><span>Accept</span>';
    button.addEventListener("click", () => updateFriendship(user.friendship_id, "accept", button));
  } else if (user.friendship_status === "outgoing") {
    button.disabled = true;
    button.innerHTML = '<i data-lucide="clock"></i><span>Pending</span>';
  } else {
    button.innerHTML = '<i data-lucide="user-plus"></i><span>Add</span>';
    button.addEventListener("click", () => requestFriend(user.id, button));
  }
  return button;
}

async function requestFriend(userId, button) {
  if (button) button.disabled = true;
  try {
    await api(`/api/users/${userId}/friend-request`, { method: "POST" });
    showToast("Friend request sent");
    await loadNotifications({ silent: true });
    await refreshPeopleContext();
  } catch (error) {
    el("status-line").textContent = error.message;
    if (button) button.disabled = false;
  }
}

async function updateFriendship(friendshipId, action, button = null) {
  if (!friendshipId) return;
  if (button) button.disabled = true;
  try {
    await api(`/api/friends/${friendshipId}/${action}`, { method: "POST" });
    showToast(action === "accept" ? "Friend request accepted" : "Friend request declined");
    await loadNotifications({ silent: true });
    await refreshPeopleContext();
  } catch (error) {
    el("status-line").textContent = error.message;
    if (button) button.disabled = false;
  }
}

async function refreshPeopleContext() {
  await loadSidebarCounts();
  if (state.view === "user-profile") {
    await loadUserProfile();
  } else if (state.view === "people") {
    await loadPeople();
  }
}

function renderRecommendations(recommendations) {
  const container = el("recommendations-list");
  container.innerHTML = "";
  el("recommendations-empty").classList.toggle("hidden", recommendations.length > 0);
  for (const recommendation of recommendations) {
    const row = socialRow(
      recommendationTitle(recommendation),
      recommendationLine(recommendation),
      recommendation.item_type === "series" ? "tv" : "send",
      recommendation.from_user,
    );
    if (recommendation.status === "unread") row.classList.add("unread");
    const actions = row.querySelector(".social-actions");
    const open = document.createElement("button");
    open.type = "button";
    open.className = "social-action";
    open.innerHTML = '<i data-lucide="play"></i><span>Open</span>';
    open.addEventListener("click", () => openRecommendation(recommendation));
    actions.appendChild(open);
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.className = "icon-button";
    dismiss.title = "Dismiss";
    dismiss.setAttribute("aria-label", "Dismiss recommendation");
    dismiss.innerHTML = '<i data-lucide="x"></i>';
    dismiss.addEventListener("click", () => updateRecommendationStatus(recommendation.id, "dismissed"));
    actions.appendChild(dismiss);
    container.appendChild(row);
  }
  icons();
}

function recommendationTitle(recommendation) {
  if (recommendation.item_type === "series") return recommendation.series?.show_title || "Series";
  return recommendation.media ? displayTitle(recommendation.media) : "Media";
}

function recommendationLine(recommendation) {
  const parts = [];
  if (recommendation.from_user?.username) parts.push(`From ${recommendation.from_user.username}`);
  if (recommendation.message) parts.push(recommendation.message);
  const item = recommendation.item_type === "series" ? recommendation.series : recommendation.media;
  if (item) {
    parts.push(recommendation.item_type === "series" ? seriesMetaLine(item) : metaLine(item));
  }
  return parts.filter(Boolean).join(" · ");
}

async function openRecommendation(recommendation) {
  await updateRecommendationStatus(recommendation.id, "seen", false);
  if (recommendation.item_type === "series") {
    await showSeriesDetail(recommendation.series?.show_title || recommendation.show_title);
  } else if (recommendation.media?.id) {
    openMediaItem(recommendation.media);
  }
}

async function updateRecommendationStatus(id, status, reload = true) {
  await api(`/api/recommendations/${id}`, {
    method: "PUT",
    body: JSON.stringify({ status }),
  });
  if (reload && state.view === "people") await loadPeople();
}

function renderFriendActivity(items) {
  const container = el("friend-activity-list");
  container.innerHTML = "";
  el("friend-activity-empty").classList.toggle("hidden", items.length > 0);
  for (const item of items) {
    const media = item.media || {};
    const row = socialRow(
      displayTitle(media),
      `${item.friend?.username || "Friend"} · ${activityStatus(item)} · ${metaLine(media)}`,
      media.kind === "tv" ? "tv" : "clapperboard",
      item.friend,
    );
    row.setAttribute("role", "button");
    row.tabIndex = 0;
    row.addEventListener("click", () => {
      if (media.id) openMediaItem(media);
    });
    row.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      if (event.target instanceof Element && event.target.closest("button, a, input, select, textarea")) return;
      event.preventDefault();
      if (media.id) openMediaItem(media);
    });
    const actions = row.querySelector(".social-actions");
    if (item.friend?.id) {
      const profile = document.createElement("button");
      profile.type = "button";
      profile.className = "social-action";
      profile.innerHTML = '<i data-lucide="user-round"></i><span>Profile</span>';
      profile.addEventListener("click", (event) => {
        event.stopPropagation();
        showUserProfile(item.friend.id);
      });
      actions.appendChild(profile);
    }
    container.appendChild(row);
  }
  icons();
}

function activityStatus(item) {
  if (item.completed) return `watched ${formatDate(item.last_watched_at)}`;
  return `started ${formatDate(item.last_watched_at)}`;
}

async function showPeoplePage() {
  const peopleNav = document.querySelector('.nav[data-view="people"]');
  if (peopleNav) activateNav(peopleNav);
  state.view = "people";
  state.kind = "all";
  state.profileUserId = null;
  state.activeSeriesTitle = null;
  el("view-title").textContent = "People";
  updateRoute();
  await loadCurrentView();
}

async function showUserProfile(userId) {
  if (!userId) return;
  const peopleNav = document.querySelector('.nav[data-view="people"]');
  if (peopleNav) activateNav(peopleNav);
  state.view = "user-profile";
  state.kind = "all";
  state.profileUserId = userId;
  state.activeSeriesTitle = null;
  el("view-title").textContent = "Profile";
  clearHeaderSearch();
  updateRoute();
  await loadCurrentView();
}

async function loadUserProfile() {
  if (!state.profileUserId) {
    await showPeoplePage();
    return;
  }
  return withLoading("Loading profile", async () => {
    const data = await api(`/api/users/${state.profileUserId}/profile?limit=12`);
    renderUserProfile(data);
  });
}

function renderUserProfile(data) {
  const user = data.user || {};
  const status = friendshipStatusLine(user);
  const joined = user.created_at ? `Joined ${formatDate(user.created_at)}` : "";
  const stats = data.stats || {};
  el("user-profile-content").innerHTML = `
    <section class="profile-hero">
      <span class="profile-avatar">${avatarMarkup(user)}</span>
      <div class="profile-copy">
        <p class="eyebrow">${escapeHtml(status)}</p>
        <h3>${escapeHtml(user.username || "User")}</h3>
        <p>${escapeHtml([joined, user.role].filter(Boolean).join(" · "))}</p>
      </div>
      <div class="profile-actions"></div>
    </section>
    <div class="profile-stats">
      <div class="metric"><strong>${escapeHtml(formatNumber(stats.completed || 0))}</strong><span>Completed</span></div>
      <div class="metric"><strong>${escapeHtml(formatNumber(stats.activity_items || 0))}</strong><span>Activity items</span></div>
      <div class="metric"><strong>${escapeHtml(formatNumber(stats.lists || 0))}</strong><span>Lists</span></div>
    </div>
    ${profileTasteSection(data)}
    <section class="dashboard-section">
      <div class="section-heading">
        <div>
          <h3>Recent activity</h3>
          <p class="section-subtitle">${escapeHtml(profileActivitySummary(data))}</p>
        </div>
      </div>
      <div id="profile-activity-list" class="social-list"></div>
      <div id="profile-activity-empty" class="empty compact-empty hidden">${escapeHtml(profileActivityEmptyText(data))}</div>
    </section>
  `;
  const actions = el("user-profile-content").querySelector(".profile-actions");
  if (user.friendship_status !== "self") {
    actions.appendChild(friendshipActionButton(user));
    if (user.friendship_status === "incoming") {
      const decline = document.createElement("button");
      decline.type = "button";
      decline.className = "icon-button";
      decline.dataset.tooltip = "Decline request";
      decline.setAttribute("aria-label", `Decline ${user.username}`);
      decline.innerHTML = '<i data-lucide="x"></i>';
      decline.addEventListener("click", () => updateFriendship(user.friendship_id, "decline"));
      actions.appendChild(decline);
    }
  }
  renderProfileActivity(data.activity || [], Boolean(data.activity_visible));
  icons();
}

function profileActivitySummary(data) {
  if (!data.activity_visible) return "Private unless this friend enables activity sharing.";
  const count = data.activity?.length || 0;
  return count ? `${pluralize(count, "recent item")}` : "No shared activity yet.";
}

function profileTasteSection(data) {
  if (!data.taste_visible) return "";
  const taste = data.taste || {};
  const items = [
    ["Movie and series taste", taste.movie],
    ["Music taste", taste.music],
  ].filter(([, value]) => String(value || "").trim());
  if (!items.length) {
    return `
      <section class="dashboard-section profile-taste">
        <div class="section-heading">
          <h3>Taste</h3>
        </div>
        <p class="section-subtitle">No taste notes yet.</p>
      </section>
    `;
  }
  return `
    <section class="dashboard-section profile-taste">
      <div class="section-heading">
        <h3>Taste</h3>
      </div>
      <div class="profile-taste-grid">
        ${items.map(([label, value]) => `
          <article>
            <strong>${escapeHtml(label)}</strong>
            <p>${escapeHtml(value)}</p>
          </article>
        `).join("")}
      </div>
    </section>
  `;
}

function profileActivityEmptyText(data) {
  return data.activity_visible ? "No recent activity yet." : "This user's activity is private.";
}

function renderProfileActivity(items, visible) {
  const container = el("profile-activity-list");
  container.innerHTML = "";
  el("profile-activity-empty").classList.toggle("hidden", visible && items.length > 0);
  if (!visible) return;
  for (const item of items) {
    const row = socialRow(displayTitle(item), `${profileActivityStatus(item)} · ${metaLine(item)}`, item.kind === "music" ? "music" : item.kind === "tv" ? "tv" : "clapperboard");
    makeSocialRowClickable(row, () => openMediaItem(item), `Open ${displayTitle(item)}`);
    container.appendChild(row);
  }
}

function profileActivityStatus(item) {
  const date = formatDate(item.last_watched_at);
  if (item.progress_completed) return ["Completed", date].filter(Boolean).join(" ");
  return ["Started", date].filter(Boolean).join(" ");
}

async function loadSettings() {
  return withLoading("Loading settings", async () => {
    const [settings, tokens] = await Promise.all([api("/api/settings"), api("/api/tokens")]);
    state.settings = settings;
    state.apiTokens = tokens.items || [];
    renderSettings();
  });
}

function renderSettings() {
  const userProfile = { ...(state.user || {}), avatar_url: state.settings?.avatar_url || state.user?.avatar_url };
  if (state.user) state.user.avatar_url = userProfile.avatar_url || null;
  el("settings-avatar").innerHTML = avatarMarkup(userProfile);
  el("settings-username").textContent = state.user?.username || "Profile";
  el("settings-avatar-clear").disabled = !state.settings?.avatar_url;
  el("settings-show-activity").checked = Boolean(state.settings?.show_activity);
  el("settings-show-taste").checked = Boolean(state.settings?.show_taste);
  el("settings-ai-taste-row").classList.toggle("hidden", !state.settings?.ai_enabled);
  el("settings-movie-taste").value = state.settings?.movie_taste_description || "";
  el("settings-music-taste").value = state.settings?.music_taste_description || "";
  el("settings-status").textContent = "";
  renderBrandMark();
  renderMetadataCleanup();
  renderApiTokens();
  icons();
}

function renderMetadataCleanup(job = null) {
  const button = el("metadata-cleanup-run");
  if (!button) return;
  const running = Boolean(state.metadataCleanupJobId);
  const aiEnabled = Boolean(state.settings?.ai_enabled);
  button.disabled = running || !aiEnabled;
  button.classList.toggle("is-loading", running);
  button.innerHTML = running
    ? '<i data-lucide="loader-circle"></i><span>Cleaning</span>'
    : '<i data-lucide="wand-sparkles"></i><span>Run cleanup</span>';

  const status = el("metadata-cleanup-status");
  if (!aiEnabled) {
    status.textContent = "AI is not configured.";
  } else if (running) {
    status.textContent = metadataCleanupProgressDetail(job);
  } else if (state.metadataCleanupError) {
    status.textContent = state.metadataCleanupError;
  } else if (state.metadataCleanupResult) {
    status.textContent = metadataCleanupSummary(state.metadataCleanupResult);
  } else {
    status.textContent = "";
  }
  setMetadataCleanupProgress(running ? metadataCleanupProgressPercent(job) : false);
  renderMetadataCleanupLog();
  icons();
}

function setMetadataCleanupProgress(percent) {
  const progress = el("metadata-cleanup-progress");
  const fill = progress?.querySelector("span");
  if (!progress || !fill) return;
  if (percent === false) {
    progress.classList.add("hidden");
    progress.classList.remove("is-indeterminate");
    fill.style.width = "0%";
    return;
  }
  progress.classList.remove("hidden");
  if (percent == null || Number.isNaN(Number(percent))) {
    progress.classList.add("is-indeterminate");
    fill.style.width = "38%";
    return;
  }
  progress.classList.remove("is-indeterminate");
  fill.style.width = `${Math.max(0, Math.min(100, Number(percent))).toFixed(1)}%`;
}

function metadataCleanupProgressPercent(job) {
  if (!job) return null;
  if (job.status === "complete") return 100;
  if (job.status === "error") return false;
  if (Number(job.total) > 0 && Number(job.current) >= 0) {
    return Math.min(99, (Number(job.current) / Number(job.total)) * 100);
  }
  if (job.status === "queued") return 2;
  return null;
}

function metadataCleanupProgressDetail(job) {
  if (!job) return "Starting cleanup...";
  const parts = [];
  if (job.detail) parts.push(job.detail);
  if (Number(job.total) > 0 && Number(job.current) >= 0) {
    const current = Math.min(Number(job.current), Number(job.total));
    parts.push(`${current}/${Number(job.total)} titles`);
  }
  return parts.join(" · ") || "Cleaning metadata...";
}

function metadataCleanupSummary(result) {
  const parts = [
    `${formatNumber(result.ai_label_total || 0)} titles checked`,
    `${formatNumber(result.ai_label_changes || 0)} changed`,
  ];
  if (Number(result.ai_label_uncertain || 0) > 0) parts.push(`${formatNumber(result.ai_label_uncertain)} uncertain`);
  if (Number(result.ai_label_metadata || 0) > 0) parts.push(`${formatNumber(result.ai_label_metadata)} synopses refreshed`);
  if (Number(result.ai_label_artwork || 0) > 0) parts.push(`${formatNumber(result.ai_label_artwork)} artwork fetched`);
  if (Number(result.album_repairs || 0) > 0) parts.push(`${formatNumber(result.album_repairs)} album splits merged`);
  if (Number(result.ai_label_errors || 0) > 0) parts.push(`${formatNumber(result.ai_label_errors)} batches failed`);
  return parts.join(" · ");
}

function renderMetadataCleanupLog() {
  const container = el("metadata-cleanup-log");
  if (!container) return;
  const log = state.metadataCleanupLog || [];
  const signature = metadataCleanupLogSignature(log);
  if (container.dataset.signature === signature) return;
  const openKeys = metadataCleanupOpenDetailKeys(container);
  if (!log.length) {
    container.innerHTML = state.metadataCleanupResult
      ? '<div class="metadata-cleanup-empty">No row-level output returned.</div>'
      : '<div class="metadata-cleanup-empty">No cleanup run yet.</div>';
    container.dataset.signature = signature;
    return;
  }
  container.innerHTML = `${metadataCleanupErrorSummary(log)}${log.map(metadataCleanupLogRow).join("")}`;
  container.dataset.signature = signature;
  restoreMetadataCleanupOpenDetails(container, openKeys);
}

function metadataCleanupLogSignature(log) {
  if (!log.length) return `empty:${Boolean(state.metadataCleanupResult)}:${state.metadataCleanupError || ""}`;
  return log.map((entry, index) => [
    index,
    entry.status || "",
    entry.batch || "",
    entry.id || "",
    entry.message || "",
    (entry.changed_fields || []).join(","),
    (entry.ids || []).length,
  ].join(":")).join("|");
}

function metadataCleanupOpenDetailKeys(container) {
  return new Set(
    [...container.querySelectorAll("details[data-detail-key][open]")]
      .map((node) => node.dataset.detailKey)
      .filter(Boolean),
  );
}

function restoreMetadataCleanupOpenDetails(container, openKeys) {
  if (!openKeys.size) return;
  container.querySelectorAll("details[data-detail-key]").forEach((node) => {
    if (openKeys.has(node.dataset.detailKey)) node.open = true;
  });
}

function metadataCleanupErrorSummary(log) {
  const errors = log.filter((entry) => entry.status === "error");
  if (!errors.length) return "";
  const grouped = new Map();
  for (const entry of errors) {
    const key = entry.message || "Cleanup batch failed";
    const group = grouped.get(key) || { message: key, count: 0, batches: [] };
    group.count += 1;
    group.batches.push(entry.batch);
    grouped.set(key, group);
  }
  const rows = [...grouped.values()].map((group) => `
    <li>
      <strong>${escapeHtml(pluralize(group.count, "batch", "batches"))}</strong>
      <span>${escapeHtml(group.message)}</span>
      <small>${escapeHtml(group.batches.filter(Boolean).slice(0, 12).join(", "))}</small>
    </li>
  `).join("");
  return `
    <details class="metadata-cleanup-error-summary" data-detail-key="error-summary">
      <summary>${escapeHtml(pluralize(errors.length, "batch failure"))}</summary>
      <ul>${rows}</ul>
    </details>
  `;
}

function metadataCleanupLogRow(entry) {
  if (entry.status === "error") {
    return `
      <article class="metadata-cleanup-row is-error">
        <span class="metadata-cleanup-status-pill">error</span>
        <div>
          <strong>Batch ${escapeHtml(entry.batch || "")}</strong>
          <small>${escapeHtml(entry.message || "Cleanup batch failed")}</small>
          ${metadataCleanupErrorDetails(entry)}
        </div>
      </article>
    `;
  }
  const before = metadataCleanupSnapshotLine(entry.before || {});
  const after = metadataCleanupSnapshotLine(entry.after || {});
  const status = entry.status || "unknown";
  const changed = (entry.changed_fields || []).join(", ");
  const detail = status === "updated"
    ? `${before} -> ${after}`
    : status === "unchanged"
      ? after || before || "No label change"
      : `${before || "Unclear label"} -> ${after || "Needs review"}`;
  const meta = [
    `${metadataCleanupKindLabel(entry.kind)} #${entry.id || ""}`.trim(),
    entry.path_tail,
    changed ? `fields: ${changed}` : "",
  ].filter(Boolean).join(" · ");
  return `
    <article class="metadata-cleanup-row is-${escapeHtml(status)}">
      <span class="metadata-cleanup-status-pill">${escapeHtml(status)}</span>
      <div>
        <strong>${escapeHtml(detail)}</strong>
        <small>${escapeHtml(meta)}</small>
      </div>
    </article>
  `;
}

function metadataCleanupErrorDetails(entry) {
  const ids = (entry.ids || []).filter((id) => id != null);
  const details = entry.details || [];
  const samples = entry.samples || [];
  const detailRows = [
    entry.error_type ? ["Type", entry.error_type] : null,
    entry.item_count ? ["Items", formatNumber(entry.item_count)] : null,
    ids.length ? ["IDs", `${ids.slice(0, 32).join(", ")}${ids.length > 32 ? `, +${ids.length - 32} more` : ""}`] : null,
  ].filter(Boolean);
  const messages = details.length ? details : [entry.message || "Cleanup batch failed"];
  return `
    <details class="metadata-cleanup-error-details" data-detail-key="${escapeHtml(metadataCleanupErrorDetailKey(entry))}">
      <summary>Details</summary>
      <dl>
        ${detailRows.map(([label, value]) => `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`).join("")}
      </dl>
      <ul class="metadata-cleanup-error-messages">
        ${messages.map((message) => `<li>${escapeHtml(message)}</li>`).join("")}
      </ul>
      ${samples.length ? `
        <div class="metadata-cleanup-error-samples">
          <strong>Sample items</strong>
          <ul>${samples.map((sample) => `<li>${metadataCleanupSampleLine(sample)}</li>`).join("")}</ul>
        </div>
      ` : ""}
    </details>
  `;
}

function metadataCleanupErrorDetailKey(entry) {
  return `error:${entry.batch || ""}:${entry.message || ""}`;
}

function metadataCleanupSampleLine(sample) {
  const label = [sample.artist, sample.album || sample.show_title, sample.title].filter(Boolean).join(" - ") || sample.path_tail || `Item ${sample.id || ""}`;
  const meta = [sample.kind, sample.id ? `#${sample.id}` : "", sample.path_tail].filter(Boolean).join(" · ");
  return `<span>${escapeHtml(label)}</span><small>${escapeHtml(meta)}</small>`;
}

function metadataCleanupSnapshotLine(snapshot) {
  const show = [snapshot.show_title, seasonEpisodeLabel(snapshot), snapshot.episode_title].filter(Boolean).join(" ");
  if (show) return show;
  if (snapshot.artist || snapshot.album) {
    return [snapshot.artist, snapshot.album, snapshot.title].filter(Boolean).join(" - ");
  }
  const title = snapshot.title || snapshot.album || "Untitled";
  return [title, snapshot.year].filter(Boolean).join(" ");
}

function seasonEpisodeLabel(snapshot) {
  if (snapshot.season_number == null && snapshot.episode_number == null) return "";
  const season = snapshot.season_number == null ? 0 : Number(snapshot.season_number);
  const episode = snapshot.episode_number == null ? 0 : Number(snapshot.episode_number);
  return `S${String(season).padStart(2, "0")}E${String(episode).padStart(2, "0")}`;
}

function metadataCleanupKindLabel(kind) {
  return {
    movie: "Movie",
    video: "Video",
    tv: "Episode",
    music: "Music",
  }[kind] || "Item";
}

async function runMetadataCleanup() {
  if (!isAdmin()) {
    showToast("Admin access required", "Metadata cleanup is only available to admins.");
    return;
  }
  if (state.metadataCleanupJobId) {
    showToast("Cleanup already running", "Wait for the current metadata cleanup to finish.", 5200);
    return;
  }
  state.metadataCleanupLog = [];
  state.metadataCleanupResult = null;
  state.metadataCleanupError = "";
  state.metadataCleanupLogSignature = "";
  state.metadataCleanupJobId = "pending";
  renderMetadataCleanup({ status: "queued", detail: "Queued metadata cleanup" });
  try {
    const started = await api("/api/admin/metadata-cleanup", { method: "POST" });
    state.metadataCleanupJobId = started.job_id || null;
    if (!state.metadataCleanupJobId) throw new Error("Metadata cleanup did not return a job id");
    const result = await pollMetadataCleanupJob(state.metadataCleanupJobId);
    state.metadataCleanupResult = result;
    state.metadataCleanupLog = result.ai_label_log || [];
    await loadSidebarCounts();
    if (state.view !== "settings") await loadCurrentView();
  } catch (error) {
    const activeJobId = error.status === 409 && error.detail && typeof error.detail === "object" ? error.detail.job_id : null;
    if (activeJobId) {
      state.metadataCleanupJobId = activeJobId;
      try {
        const result = await pollMetadataCleanupJob(activeJobId);
        state.metadataCleanupResult = result;
        state.metadataCleanupLog = result.ai_label_log || [];
      } catch (pollError) {
        state.metadataCleanupError = pollError.message;
      }
    } else {
      state.metadataCleanupError = error.message;
      showToast("Metadata cleanup failed", error.message, 8000);
    }
  } finally {
    state.metadataCleanupJobId = null;
    renderMetadataCleanup();
  }
}

async function pollMetadataCleanupJob(jobId) {
  while (true) {
    await sleep(900);
    const job = await api(`/api/admin/metadata-cleanup/jobs/${encodeURIComponent(jobId)}`);
    if (Array.isArray(job.log)) state.metadataCleanupLog = job.log;
    if (job.summary) state.metadataCleanupResult = job.summary;
    renderMetadataCleanup(job);
    if (job.status === "complete") {
      if (job.result?.ai_label_log) state.metadataCleanupLog = job.result.ai_label_log;
      return job.result || { status: "ok" };
    }
    if (job.status === "error") throw new Error(job.error || job.detail || "Metadata cleanup failed");
  }
}

function renderApiTokens() {
  const created = el("api-token-created");
  if (state.apiTokenCreated?.token) {
    created.classList.remove("hidden");
    created.innerHTML = `
      <div>
        <strong>${escapeHtml(state.apiTokenCreated.name)}</strong>
        <small>Copy this token now. It will not be shown again.</small>
      </div>
      <input readonly value="${escapeHtml(state.apiTokenCreated.token)}" aria-label="New API token" />
      <button type="button" class="icon-button" data-action="copy-token" data-tooltip="Copy token" aria-label="Copy token"><i data-lucide="copy"></i></button>
    `;
    created.querySelector('[data-action="copy-token"]').addEventListener("click", () => copyText(state.apiTokenCreated.token, "API token copied"));
  } else {
    created.classList.add("hidden");
    created.innerHTML = "";
  }

  const list = el("api-token-list");
  list.innerHTML = "";
  const tokens = state.apiTokens || [];
  el("api-token-empty").classList.toggle("hidden", tokens.length > 0);
  for (const token of tokens) {
    const row = document.createElement("article");
    row.className = `social-row api-token-row ${token.revoked ? "is-revoked" : ""}`;
    row.innerHTML = `
      <span class="social-avatar"><i data-lucide="${token.revoked ? "key-round" : "shield-check"}"></i></span>
      <span class="social-copy">
        <strong>${escapeHtml(token.name || "API token")}</strong>
        <small>${escapeHtml(apiTokenLine(token))}</small>
      </span>
      <span class="request-status">${escapeHtml(token.revoked ? "Revoked" : "Active")}</span>
      <span class="social-actions"></span>
    `;
    const actions = row.querySelector(".social-actions");
    if (!token.revoked) {
      const revoke = document.createElement("button");
      revoke.type = "button";
      revoke.className = "icon-button danger-button";
      revoke.dataset.tooltip = "Revoke token";
      revoke.setAttribute("aria-label", `Revoke ${token.name || "API token"}`);
      revoke.innerHTML = '<i data-lucide="trash-2"></i>';
      revoke.addEventListener("click", () => revokeApiToken(token.id, revoke));
      actions.appendChild(revoke);
    }
    list.appendChild(row);
  }
}

function apiTokenLine(token) {
  const parts = [`Prefix ${token.token_prefix || "hidden"}`];
  if (token.last_used_at) parts.push(`last used ${formatDateTime(token.last_used_at)}`);
  else parts.push("never used");
  if (token.revoked_at) parts.push(`revoked ${formatDateTime(token.revoked_at)}`);
  else if (token.created_at) parts.push(`created ${formatDateTime(token.created_at)}`);
  return parts.join(" · ");
}

async function copyText(text, toastTitle = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
    showToast(toastTitle);
  } catch (_) {
    showToast("Copy failed", "Select the token and copy it manually.", 8000);
  }
}

async function createApiToken(event) {
  event.preventDefault();
  const input = el("api-token-name");
  const name = input.value.trim();
  if (!name) {
    showToast("Token name required", "Add a short name for this token.", 8000);
    input.focus();
    return;
  }
  const button = event.submitter || event.currentTarget.querySelector("button");
  if (button) button.disabled = true;
  try {
    const created = await api("/api/tokens", {
      method: "POST",
      body: JSON.stringify({ name }),
    });
    state.apiTokenCreated = { name: created.item?.name || name, token: created.token };
    state.apiTokens = [created.item, ...state.apiTokens.filter((item) => item.id !== created.item.id)];
    input.value = "";
    renderApiTokens();
    showToast("API token created", "Copy it before leaving settings.");
  } catch (error) {
    showToast("Token creation failed", error.message, 8000);
  } finally {
    if (button) button.disabled = false;
  }
}

async function revokeApiToken(id, button) {
  if (button) button.disabled = true;
  try {
    await api(`/api/tokens/${id}`, { method: "DELETE" });
    state.apiTokenCreated = null;
    const tokens = await api("/api/tokens");
    state.apiTokens = tokens.items || [];
    renderApiTokens();
    showToast("API token revoked");
  } catch (error) {
    showToast("Revoke failed", error.message, 8000);
    if (button) button.disabled = false;
  }
}

async function uploadSelectedAvatar(event) {
  const input = event.target;
  const file = input.files?.[0];
  input.value = "";
  if (!file) return;
  if (!file.type.startsWith("image/")) {
    showToast("Avatar upload failed", "Choose an image file.", 8000);
    return;
  }
  if (file.size > 2 * 1024 * 1024) {
    showToast("Avatar upload failed", "Choose an image up to 2 MB.", 8000);
    return;
  }
  el("settings-status").textContent = "Uploading...";
  try {
    const dataUrl = await fileToDataUrl(file);
    state.settings = await api("/api/settings/avatar", {
      method: "PUT",
      body: JSON.stringify({ data_url: dataUrl }),
    });
    if (state.user) state.user.avatar_url = state.settings.avatar_url;
    renderSettings();
    showToast("Avatar updated");
  } catch (error) {
    el("settings-status").textContent = error.message;
    showToast("Avatar upload failed", error.message, 8000);
  }
}

function fileToDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Could not read the selected file"));
    reader.readAsDataURL(file);
  });
}

async function clearAvatar() {
  el("settings-avatar-clear").disabled = true;
  el("settings-status").textContent = "Removing...";
  try {
    state.settings = await api("/api/settings/avatar", { method: "DELETE" });
    if (state.user) state.user.avatar_url = null;
    renderSettings();
    showToast("Avatar removed");
  } catch (error) {
    el("settings-status").textContent = error.message;
    el("settings-avatar-clear").disabled = !state.settings?.avatar_url;
  }
}

function openFeedbackDialog() {
  const dialog = el("feedback-dialog");
  el("feedback-message").value = "";
  el("feedback-status").textContent = "";
  dialog.showModal();
  updateOverlayScrollLock();
  icons();
  el("feedback-message").focus();
}

function closeFeedbackDialog() {
  const dialog = el("feedback-dialog");
  if (dialog.open) dialog.close();
  updateOverlayScrollLock();
}

async function submitFeedback(event) {
  event.preventDefault();
  const message = el("feedback-message").value.trim();
  if (message.length < 3) {
    el("feedback-status").textContent = "Add a little more detail.";
    return;
  }
  const button = el("feedback-form").querySelector('button[type="submit"]');
  button.disabled = true;
  el("feedback-status").textContent = "Sending...";
  try {
    await api("/api/feedback", {
      method: "POST",
      body: JSON.stringify({ message }),
    });
    closeFeedbackDialog();
    showToast("Feedback sent", "Thanks, it is now visible to admins.");
    await loadSidebarCounts();
  } catch (error) {
    el("feedback-status").textContent = error.message;
    showToast("Feedback failed", error.message, 8000);
  } finally {
    button.disabled = false;
  }
}

async function saveMovieTaste() {
  const button = el("settings-save-taste");
  button.disabled = true;
  el("settings-status").textContent = "Saving...";
  try {
    state.settings = await api("/api/settings", {
      method: "PATCH",
      body: JSON.stringify({
        movie_taste_description: el("settings-movie-taste").value,
        music_taste_description: el("settings-music-taste").value,
      }),
    });
    renderSettings();
    el("settings-status").textContent = "Saved";
    showToast("Taste saved");
  } catch (error) {
    el("settings-status").textContent = error.message;
    showToast("Taste save failed", error.message, 8000);
  } finally {
    button.disabled = false;
  }
}

async function loadFeedback() {
  return withLoading("Loading feedback", async () => {
    const data = await api("/api/admin/feedback");
    renderFeedback(data);
  });
}

function renderFeedback(data) {
  const counts = data.counts || {};
  el("feedback-summary").innerHTML = `
    ${metricsSummaryCard("Open", counts.open || 0, "Needs review")}
    ${metricsSummaryCard("Seen", counts.seen || 0, "Reviewed")}
    ${metricsSummaryCard("Handled", counts.handled || 0, "Resolved", "feedback-status", "handled")}
  `;
  bindFeedbackSummaryCards();
  const container = el("feedback-list");
  const items = data.items || [];
  container.innerHTML = "";
  el("feedback-empty").classList.toggle("hidden", items.length > 0);
  for (const item of items) {
    const row = document.createElement("article");
    row.className = `social-row feedback-row status-${item.status || "open"}`;
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    row.innerHTML = `
      <span class="social-avatar"><i data-lucide="message-square-warning"></i></span>
      <span class="social-copy">
        <strong>${escapeHtml(item.user?.username || "Unknown user")}</strong>
        <small>${escapeHtml(feedbackLine(item))}</small>
        <p class="feedback-message">${escapeHtml(item.message || "")}</p>
      </span>
      <span class="request-status">${escapeHtml(feedbackStatusLabel(item.status))}</span>
      <span class="social-actions"></span>
    `;
    const actions = row.querySelector(".social-actions");
    if (item.status === "open") {
      actions.appendChild(feedbackActionButton(item, "seen", "eye", "Seen"));
      actions.appendChild(feedbackActionButton(item, "handled", "check-circle", "Handled"));
    } else if (item.status === "seen") {
      actions.appendChild(feedbackActionButton(item, "open", "rotate-ccw", "Reopen"));
      actions.appendChild(feedbackActionButton(item, "handled", "check-circle", "Handled"));
    }
    row.addEventListener("click", (event) => {
      if (isInteractiveTarget(event.target)) return;
      openFeedbackDetail(item);
    });
    row.addEventListener("keydown", (event) => {
      if (isInteractiveTarget(event.target)) return;
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      openFeedbackDetail(item);
    });
    container.appendChild(row);
  }
  icons();
}

function bindFeedbackSummaryCards() {
  el("feedback-summary").querySelectorAll("[data-feedback-status]").forEach((button) => {
    button.addEventListener("click", () => openFeedbackStatusPreview(button.dataset.feedbackStatus));
  });
}

function feedbackLine(item) {
  const parts = [];
  if (item.created_at) parts.push(formatDateTime(item.created_at));
  if (item.handled_by_user?.username && item.handled_at) {
    parts.push(`${feedbackStatusLabel(item.status)} by ${item.handled_by_user.username} ${formatDate(item.handled_at)}`);
  }
  return parts.join(" · ");
}

function feedbackStatusLabel(status) {
  return { open: "Open", seen: "Seen", handled: "Handled" }[status] || "Open";
}

function feedbackActionButton(item, status, icon, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "icon-button";
  button.dataset.tooltip = label;
  button.setAttribute("aria-label", `${label} feedback`);
  button.innerHTML = `<i data-lucide="${icon}"></i>`;
  button.addEventListener("click", async (event) => {
    event.stopPropagation();
    await updateFeedbackStatus(item, status);
  });
  return button;
}

async function updateFeedbackStatus(item, status) {
  try {
    await api(`/api/admin/feedback/${item.id}`, {
      method: "PATCH",
      body: JSON.stringify({ status }),
    });
    showToast(status === "handled" ? "Feedback handled" : "Feedback updated");
    await Promise.all([loadFeedback(), loadSidebarCounts()]);
  } catch (error) {
    showToast("Feedback update failed", error.message, 8000);
  }
}

async function openFeedbackStatusPreview(status) {
  if (!status) return;
  try {
    const data = await api(`/api/admin/feedback?status=${encodeURIComponent(status)}&include_handled=true&limit=250`);
    openFeedbackDetailList(data.items || [], {
      title: `${feedbackStatusLabel(status)} feedback`,
      subtitle: `${pluralize((data.items || []).length, "item")} in this bucket`,
    });
  } catch (error) {
    showToast("Feedback preview failed", error.message, 8000);
  }
}

function openFeedbackDetail(item) {
  openFeedbackDetailList([item], {
    title: "Feedback detail",
    subtitle: feedbackLine(item),
  });
}

function openFeedbackDetailList(items, options = {}) {
  openAdminDetailDialog({
    eyebrow: "Feedback",
    title: options.title || "Feedback",
    subtitle: options.subtitle || "",
    empty: "No feedback in this bucket.",
    items,
    renderItem: renderFeedbackPreviewRow,
  });
}

function renderFeedbackPreviewRow(item) {
  const row = document.createElement("article");
  row.className = `social-row feedback-row preview-row status-${item.status || "open"}`;
  row.innerHTML = `
    <span class="social-avatar"><i data-lucide="message-square-warning"></i></span>
    <span class="social-copy">
      <strong>${escapeHtml(item.user?.username || "Unknown user")}</strong>
      <small>${escapeHtml(feedbackLine(item))}</small>
      <p class="feedback-message">${escapeHtml(item.message || "")}</p>
    </span>
    <span class="request-status">${escapeHtml(feedbackStatusLabel(item.status))}</span>
    <span class="social-actions"></span>
  `;
  const actions = row.querySelector(".social-actions");
  if (item.status === "handled") {
    actions.appendChild(feedbackPreviewActionButton(item, "open", "rotate-ccw", "Reopen"));
  } else if (item.status === "open") {
    actions.appendChild(feedbackPreviewActionButton(item, "seen", "eye", "Seen"));
    actions.appendChild(feedbackPreviewActionButton(item, "handled", "check-circle", "Handled"));
  } else if (item.status === "seen") {
    actions.appendChild(feedbackPreviewActionButton(item, "open", "rotate-ccw", "Reopen"));
    actions.appendChild(feedbackPreviewActionButton(item, "handled", "check-circle", "Handled"));
  }
  return row;
}

function feedbackPreviewActionButton(item, status, icon, label) {
  const button = feedbackActionButton(item, status, icon, label);
  button.addEventListener("click", closeAdminDetailDialog, { once: true });
  return button;
}

async function loadMovieRequests() {
  return withLoading("Loading movie requests", async () => {
    const data = await api("/api/admin/movie-requests");
    state.movieRequests = data.items || [];
    renderMovieRequests(data);
  });
}

function renderMovieRequests(data) {
  const counts = data.counts || {};
  el("movie-requests-summary").innerHTML = `
    ${metricsSummaryCard("Pending", counts.pending || 0, "Needs review")}
    ${metricsSummaryCard("Added", counts.added || 0, "In library", "request-status", "added")}
    ${metricsSummaryCard("In progress", counts.handled || 0, "Being handled", "request-status", "handled")}
  `;
  bindMovieRequestSummaryCards();
  const container = el("movie-requests-list");
  const requests = data.items || [];
  container.innerHTML = "";
  el("movie-requests-empty").classList.toggle("hidden", requests.length > 0);
  for (const request of requests) {
    const row = document.createElement("article");
    row.className = `social-row movie-request-row status-${request.status || "pending"}`;
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    row.innerHTML = `
      <span class="social-avatar movie-request-art">${movieRequestArt(request)}</span>
      <span class="social-copy">
        <strong>${escapeHtml(request.title || "Untitled")}</strong>
        <small>${escapeHtml(movieRequestLine(request))}</small>
      </span>
      <span class="request-status">${escapeHtml(requestStatusLabel(request.status))}</span>
      <span class="social-actions"></span>
    `;
    const actions = row.querySelector(".social-actions");
    if (request.external_url) {
      const open = document.createElement("button");
      open.type = "button";
      open.className = "icon-button";
      open.dataset.tooltip = "Open source";
      open.setAttribute("aria-label", `Open ${request.title}`);
      open.innerHTML = '<i data-lucide="external-link"></i>';
      open.addEventListener("click", (event) => {
        event.stopPropagation();
        window.open(request.external_url, "_blank", "noopener");
      });
      actions.appendChild(open);
    }
    if (request.status === "pending") {
      actions.appendChild(movieRequestActionButton(request, "added", "library", "Added"));
      actions.appendChild(movieRequestActionButton(request, "handled", "hand", "Handle"));
    } else {
      actions.appendChild(movieRequestActionButton(request, "pending", "rotate-ccw", "Reopen"));
    }
    row.addEventListener("click", (event) => {
      if (isInteractiveTarget(event.target)) return;
      openMovieRequestDetail(request);
    });
    row.addEventListener("keydown", (event) => {
      if (isInteractiveTarget(event.target)) return;
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      openMovieRequestDetail(request);
    });
    container.appendChild(row);
  }
  icons();
}

function bindMovieRequestSummaryCards() {
  el("movie-requests-summary").querySelectorAll("[data-request-status]").forEach((button) => {
    button.addEventListener("click", () => openMovieRequestStatusPreview(button.dataset.requestStatus));
  });
}

function movieRequestArt(request) {
  if (request.image_url) {
    return `<img src="${escapeHtml(request.image_url)}" alt="" loading="lazy" referrerpolicy="no-referrer" />`;
  }
  return '<i data-lucide="film"></i>';
}

function movieRequestLine(request) {
  const parts = [];
  if (request.user?.username) parts.push(`Requested by ${request.user.username}`);
  if (request.year) parts.push(String(request.year));
  if (request.provider) parts.push(String(request.provider));
  if (request.created_at) parts.push(formatDateTime(request.created_at));
  if (request.handled_by_user?.username && request.handled_at) {
    parts.push(`${requestStatusLabel(request.status)} by ${request.handled_by_user.username} ${formatDate(request.handled_at)}`);
  }
  return parts.join(" · ");
}

function requestStatusLabel(status) {
  return { pending: "Pending", handled: "In progress", added: "Added" }[status] || "Pending";
}

function movieRequestActionButton(request, status, icon, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "social-action";
  button.innerHTML = `<i data-lucide="${icon}"></i><span>${escapeHtml(label)}</span>`;
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    updateMovieRequestStatus(request.id, status, button);
  });
  return button;
}

async function updateMovieRequestStatus(id, status, button) {
  if (button) button.disabled = true;
  try {
    await patchMovieRequestStatus(id, status);
    showToast("Movie request updated", requestStatusLabel(status));
    await Promise.all([loadMovieRequests(), loadSidebarCounts()]);
  } catch (error) {
    if (status === "added" && error.status === 409 && error.detail?.requires_confirmation) {
      const message = `${error.detail.message || "This movie was not found in the library."} Mark it as added anyway?`;
      if (window.confirm(message)) {
        try {
          await patchMovieRequestStatus(id, status, true);
          showToast("Movie request updated", requestStatusLabel(status));
          await Promise.all([loadMovieRequests(), loadSidebarCounts()]);
          return;
        } catch (forceError) {
          showToast("Update failed", forceError.message, 8000);
        }
      }
    } else {
      showToast("Update failed", error.message, 8000);
    }
    if (button) button.disabled = false;
  }
}

function patchMovieRequestStatus(id, status, force = false) {
  return api(`/api/admin/movie-requests/${id}`, {
    method: "PATCH",
    body: JSON.stringify({ status, force }),
  });
}

async function openMovieRequestStatusPreview(status) {
  if (!status) return;
  try {
    const data = await api(`/api/admin/movie-requests?status=${encodeURIComponent(status)}&limit=250`);
    openMovieRequestDetailList(data.items || [], {
      title: `${requestStatusLabel(status)} requests`,
      subtitle: `${pluralize((data.items || []).length, "request")} in this bucket`,
    });
  } catch (error) {
    showToast("Request preview failed", error.message, 8000);
  }
}

function openMovieRequestDetail(request) {
  openMovieRequestDetailList([request], {
    title: "Request detail",
    subtitle: movieRequestLine(request),
  });
}

function openMovieRequestDetailList(items, options = {}) {
  openAdminDetailDialog({
    eyebrow: "Requests",
    title: options.title || "Movie requests",
    subtitle: options.subtitle || "",
    empty: "No requests in this bucket.",
    items,
    renderItem: renderMovieRequestPreviewRow,
  });
}

function renderMovieRequestPreviewRow(request) {
  const row = document.createElement("article");
  row.className = `social-row movie-request-row preview-row status-${request.status || "pending"}`;
  row.innerHTML = `
    <span class="social-avatar movie-request-art">${movieRequestArt(request)}</span>
    <span class="social-copy">
      <strong>${escapeHtml(request.title || "Untitled")}</strong>
      <small>${escapeHtml(movieRequestLine(request))}</small>
      ${request.subtitle ? `<p class="feedback-message">${escapeHtml(request.subtitle)}</p>` : ""}
    </span>
    <span class="request-status">${escapeHtml(requestStatusLabel(request.status))}</span>
    <span class="social-actions"></span>
  `;
  const actions = row.querySelector(".social-actions");
  if (request.external_url) {
    const open = document.createElement("button");
    open.type = "button";
    open.className = "icon-button";
    open.dataset.tooltip = "Open source";
    open.setAttribute("aria-label", `Open ${request.title}`);
    open.innerHTML = '<i data-lucide="external-link"></i>';
    open.addEventListener("click", () => window.open(request.external_url, "_blank", "noopener"));
    actions.appendChild(open);
  }
  if (request.status === "pending") {
    actions.appendChild(movieRequestPreviewActionButton(request, "added", "library", "Added"));
    actions.appendChild(movieRequestPreviewActionButton(request, "handled", "hand", "Handle"));
  } else {
    actions.appendChild(movieRequestPreviewActionButton(request, "pending", "rotate-ccw", "Reopen"));
  }
  return row;
}

function movieRequestPreviewActionButton(request, status, icon, label) {
  const button = movieRequestActionButton(request, status, icon, label);
  button.addEventListener("click", closeAdminDetailDialog, { once: true });
  return button;
}

function openAdminDetailDialog({ eyebrow, title, subtitle, empty, items, renderItem }) {
  const dialog = el("admin-detail-dialog");
  el("admin-detail-eyebrow").textContent = eyebrow || "Admin";
  el("admin-detail-title").textContent = title || "Preview";
  el("admin-detail-subtitle").textContent = subtitle || "";
  const body = el("admin-detail-body");
  body.innerHTML = "";
  if (!items?.length) {
    body.innerHTML = `<div class="empty compact-empty">${escapeHtml(empty || "No items.")}</div>`;
  } else {
    for (const item of items) body.appendChild(renderItem(item));
  }
  dialog.showModal();
  updateOverlayScrollLock();
  icons();
}

function closeAdminDetailDialog() {
  const dialog = el("admin-detail-dialog");
  if (dialog?.open) dialog.close();
  updateOverlayScrollLock();
}

async function loadAppMetrics() {
  return withLoading("Loading app metrics", async () => {
    const metrics = await api("/api/admin/metrics");
    renderAppMetrics(metrics);
  });
}

function renderAppMetrics(metrics) {
  el("metrics-generated").textContent = metrics.generated_at ? `Updated ${formatDateTime(metrics.generated_at)}` : "";
  el("metrics-summary").innerHTML = `
    ${metricsSummaryCard("Users", metrics.users?.total || 0, `${formatNumber(metrics.users?.by_role?.admin || 0)} admins`)}
    ${metricsSummaryCard("Media", metrics.media?.total || 0, formatBytes(metrics.media?.storage_bytes || 0))}
    ${metricsSummaryCard("Active sessions", metrics.playback?.active_sessions || 0, `${formatNumber(metrics.playback?.in_progress || 0)} in progress`)}
    ${metricsSummaryCard("Database", formatBytes(metrics.app?.database_size_bytes || 0), "SQLite")}
  `;
  const sections = el("metrics-sections");
  sections.innerHTML = "";
  sections.appendChild(metricsPanel("Media by type", "film", metricsMediaRows(metrics.media?.by_kind || [])));
  sections.appendChild(metricsPanel("Libraries", "folder", metricsMediaRows(metrics.media?.by_library || [])));
  sections.appendChild(metricsPanel("Users and lists", "users", metricsKeyRows([
    ["Activity sharing", metrics.users?.sharing_activity || 0],
    ["Lists", metrics.lists?.total || 0],
    ["List items", metrics.lists?.items || 0],
    ["Friendships", sumMetricMap(metrics.social?.friendships)],
    ["Recommendations", sumMetricMap(metrics.social?.recommendations)],
  ])));
  sections.appendChild(metricsPanel("Playback", "circle-play", metricsKeyRows([
    ["Active sessions", metrics.playback?.active_sessions || 0],
    ["Resume items", metrics.playback?.in_progress || 0],
    ["Completed items", metrics.playback?.completed || 0],
    ["Events last 7 days", metrics.playback?.events_7d || 0],
  ])));
  sections.appendChild(metricsPanel("Catalog health", "activity", metricsKeyRows([
    ["Subtitles", metrics.media?.subtitles || 0],
    ["Items with art", metrics.media?.with_art || 0],
    ["Hidden duplicates", metrics.media?.duplicates || 0],
    ["Open registration", metrics.app?.open_registration ? "On" : "Off"],
    ["Direct imports", metrics.app?.direct_downloads_enabled ? "On" : "Off"],
    ["TVMaze scraping", metrics.app?.tvmaze_enabled ? "On" : "Off"],
  ])));
  sections.appendChild(metricsPanel("Imports", "download", metricsDownloadRows(metrics.downloads?.by_status || [], metrics.downloads?.recent || [])));
  sections.appendChild(metricsPanel("Recent events", "bell", metricsEventRows(metrics.recent_events || [])));
  icons();
}

function metricsSummaryCard(label, value, detail, dataName = "", dataValue = "") {
  const body = `<strong>${escapeHtml(value)}</strong><span>${escapeHtml(label)}</span>${detail ? `<small>${escapeHtml(detail)}</small>` : ""}`;
  if (!dataName) return `<div class="metric">${body}</div>`;
  return `<button type="button" class="metric metric-button" data-${escapeHtml(dataName)}="${escapeHtml(dataValue)}">${body}</button>`;
}

function metricsPanel(title, icon, body) {
  const section = document.createElement("section");
  section.className = "metrics-panel";
  section.innerHTML = `
    <div class="catalog-section-heading">
      <span><i data-lucide="${icon}"></i></span>
      <div>
        <h3>${escapeHtml(title)}</h3>
      </div>
    </div>
    ${body}
  `;
  return section;
}

function metricsMediaRows(rows) {
  if (!rows.length) return '<div class="muted-row">No data yet.</div>';
  return `
    <div class="metrics-table">
      ${rows.map((row) => `
        <div class="metrics-row">
          <span><strong>${escapeHtml(metricLabel(row.name))}</strong>${row.duration_seconds ? `<small>${escapeHtml(formatRuntime(row.duration_seconds))}</small>` : ""}</span>
          <span>${escapeHtml(formatNumber(row.count || 0))}</span>
          <span>${escapeHtml(formatBytes(row.size_bytes || 0))}</span>
        </div>
      `).join("")}
    </div>
  `;
}

function metricsKeyRows(rows) {
  return `
    <div class="metrics-table">
      ${rows.map(([label, value]) => `
        <div class="metrics-row two-col">
          <span><strong>${escapeHtml(label)}</strong></span>
          <span>${escapeHtml(typeof value === "number" ? formatNumber(value) : value)}</span>
        </div>
      `).join("")}
    </div>
  `;
}

function metricsDownloadRows(statusRows, recentRows) {
  const statuses = statusRows.length ? statusRows.map((row) => `
    <div class="metrics-row">
      <span><strong>${escapeHtml(metricLabel(row.name))}</strong><small>${escapeHtml(formatBytes(row.bytes_downloaded || 0))} downloaded</small></span>
      <span>${escapeHtml(formatNumber(row.count || 0))}</span>
      <span>${escapeHtml(formatBytes(row.bytes_total || 0))}</span>
    </div>
  `).join("") : '<div class="muted-row">No imports yet.</div>';
  const recent = recentRows.length ? `
    <div class="metrics-recent">
      ${recentRows.map((item) => `
        <div class="metrics-row two-col">
          <span><strong>${escapeHtml(item.filename || item.id)}</strong><small>${escapeHtml([item.target, formatDateTime(item.updated_at)].filter(Boolean).join(" · "))}</small></span>
          <span>${escapeHtml(metricLabel(item.status))}</span>
        </div>
      `).join("")}
    </div>
  ` : "";
  return `<div class="metrics-table">${statuses}</div>${recent}`;
}

function metricsEventRows(rows) {
  if (!rows.length) return '<div class="muted-row">No recent app events.</div>';
  return `
    <div class="metrics-table">
      ${rows.map((item) => `
        <div class="metrics-row two-col">
          <span><strong>${escapeHtml(item.title || metricLabel(item.event_type))}</strong><small>${escapeHtml(item.body || metricLabel(item.event_type))}</small></span>
          <span>${escapeHtml(formatDateTime(item.created_at))}</span>
        </div>
      `).join("")}
    </div>
  `;
}

function sumMetricMap(value) {
  if (!value || typeof value !== "object") return 0;
  return Object.values(value).reduce((total, item) => total + Number(item || 0), 0);
}

function metricLabel(value) {
  return String(value || "unknown")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

async function saveUserSettings(event) {
  const checkbox = event.target;
  const field = checkbox.id === "settings-show-taste" ? "show_taste" : "show_activity";
  const enabledText = field === "show_taste" ? "Taste sharing is on." : "Activity sharing is on.";
  const disabledText = field === "show_taste" ? "Taste sharing is off." : "Activity sharing is off.";
  checkbox.disabled = true;
  el("settings-status").textContent = "Saving...";
  try {
    state.settings = await api("/api/settings", {
      method: "PATCH",
      body: JSON.stringify({ [field]: checkbox.checked }),
    });
    renderSettings();
    el("settings-status").textContent = "Saved";
    showToast("Settings saved", checkbox.checked ? enabledText : disabledText);
  } catch (error) {
    checkbox.checked = !checkbox.checked;
    el("settings-status").textContent = error.message;
  } finally {
    checkbox.disabled = false;
  }
}

function avatarMarkup(user, icon = "user-round") {
  if (user?.avatar_url) {
    return `<img src="${escapeHtml(user.avatar_url)}" alt="" loading="lazy" />`;
  }
  return `<i data-lucide="${icon}"></i>`;
}

function socialRow(title, subtitle, icon, user = null) {
  const row = document.createElement("article");
  row.className = "social-row";
  row.innerHTML = `
    <span class="social-avatar">${avatarMarkup(user, icon)}</span>
    <span class="social-copy">
      <strong>${escapeHtml(title || "")}</strong>
      <small>${escapeHtml(subtitle || "")}</small>
    </span>
    <span class="social-actions"></span>
  `;
  return row;
}

function makeSocialRowClickable(row, action, label) {
  row.setAttribute("role", "button");
  row.tabIndex = 0;
  if (label) row.setAttribute("aria-label", label);
  row.addEventListener("click", (event) => {
    if (event.target instanceof Element && event.target.closest("button, a, input, select, textarea")) return;
    action();
  });
  row.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    if (event.target instanceof Element && event.target.closest("button, a, input, select, textarea")) return;
    event.preventDefault();
    action();
  });
}

async function loadMedia() {
  return withLoading(mediaLoadingLabel(), async () => {
    const mode = shouldShowAlbumBrowser() ? "albums" : "media";
    resetPagedList(mode);
    state.media = [];
    state.albums = [];
    prepareLibraryGrid(mode);
    if (mode === "albums") {
      await loadLists();
      renderMusicPlaylists(state.lists.filter((list) => list.kind === "listening"));
    } else {
      hideMusicPlaylists();
    }
    clearLibraryDetail();
    renderActiveFilters();
    await loadNextLibraryPage();
  });
}

function shouldShowAlbumBrowser() {
  return state.kind === "music" && !state.query && Object.keys(state.filters).length === 0;
}

async function loadMusicAlbums() {
  return loadMedia();
}

function hideMusicPlaylists() {
  const section = el("music-playlists");
  if (!section) return;
  section.classList.add("hidden");
  section.innerHTML = "";
}

function mediaLoadingLabel() {
  if (state.filters.added_within_days) return "Loading new movies";
  if (state.query) return "Searching library";
  if (state.kind === "movie") return "Loading movies";
  if (state.kind === "music") return "Loading music";
  if (state.kind === "tv") return "Loading episodes";
  return "Loading library";
}

function resetPagedList(mode) {
  state.pagedList = {
    key: currentPagedListKey(mode),
    mode,
    loading: false,
    done: false,
    offset: 0,
    total: 0,
    limit: LIST_PAGE_SIZE,
    token: state.pagedList.token + 1,
  };
  updateListLoadMore(mode);
}

function currentPagedListKey(mode) {
  return JSON.stringify({
    view: state.view,
    kind: state.kind,
    query: state.query,
    filters: state.filters,
    sort: currentListSort(mode),
  });
}

function listSortStateKey(mode) {
  if (mode === "series") return "series";
  if (mode === "albums") return "music";
  return state.kind || "all";
}

function currentListSort(mode) {
  const options = LIST_SORT_OPTIONS[mode] || LIST_SORT_OPTIONS.media;
  const fallback = mode === "albums" ? "artist_asc" : "title_asc";
  const value = state.listSort[listSortStateKey(mode)] || fallback;
  return options.some(([key]) => key === value) ? value : fallback;
}

function setCurrentListSort(mode, value) {
  state.listSort[listSortStateKey(mode)] = value;
}

function listCountLabel(mode) {
  if (mode === "albums") return "album";
  if (mode === "series") return "series";
  return "title";
}

function renderListControls(id, mode, loaded, total) {
  const container = el(id);
  if (!container) return;
  const options = LIST_SORT_OPTIONS[mode] || LIST_SORT_OPTIONS.media;
  const current = currentListSort(mode);
  container.classList.remove("hidden");
  container.innerHTML = `
    <label class="list-sort-control">
      <span>Sort</span>
      <select aria-label="Sort ${escapeHtml(listCountLabel(mode))} list">
        ${options.map(([value, label]) => `<option value="${escapeHtml(value)}"${value === current ? " selected" : ""}>${escapeHtml(label)}</option>`).join("")}
      </select>
    </label>
    <span class="list-count">${escapeHtml(listLoadedText(mode, loaded, total))}</span>
  `;
  container.querySelector("select").addEventListener("change", async (event) => {
    setCurrentListSort(mode, event.target.value);
    if (state.view === "series") await loadCurrentView();
    else await loadMedia();
  });
}

function listLoadedText(mode, loaded, total) {
  const label = listCountLabel(mode);
  const noun = mode === "series" || Number(total) === 1 ? label : `${label}s`;
  if (total > 0) return `${formatNumber(Math.min(loaded, total))} of ${formatNumber(total)} ${noun}`;
  return `0 ${mode === "series" ? label : `${label}s`}`;
}

async function loadNextLibraryPage() {
  const mode = shouldShowAlbumBrowser() ? "albums" : "media";
  if (state.view !== "library" || state.pagedList.mode !== mode || state.pagedList.loading || state.pagedList.done) return;
  const token = state.pagedList.token;
  state.pagedList.loading = true;
  updateListLoadMore(mode);
  try {
    const data = mode === "albums" ? await fetchAlbumPage() : await fetchMediaPage();
    if (state.pagedList.token !== token || state.view !== "library") return;
    const items = data.items || [];
    state.pagedList.total = Number(data.total || 0);
    state.pagedList.offset += items.length;
    state.pagedList.done = !items.length || state.pagedList.offset >= state.pagedList.total || items.length < state.pagedList.limit;
    if (mode === "albums") {
      state.albums.push(...items);
      appendAlbumList("grid", "empty", items, state.albums.length);
      renderListControls("library-list-controls", mode, state.albums.length, state.pagedList.total);
    } else {
      state.media.push(...items);
      appendMediaList("grid", "empty", items, state.media.length);
      renderListControls("library-list-controls", mode, state.media.length, state.pagedList.total);
    }
  } finally {
    if (state.pagedList.token === token && state.view === "library" && state.pagedList.mode === mode) {
      state.pagedList.loading = false;
      updateListLoadMore(mode);
      observeListLoadMore(mode);
    }
  }
}

function fetchMediaPage() {
  const params = new URLSearchParams({
    kind: state.kind,
    limit: String(state.pagedList.limit),
    offset: String(state.pagedList.offset),
    sort: currentListSort("media"),
  });
  if (state.query) params.set("q", state.query);
  for (const [key, value] of Object.entries(state.filters)) {
    if (value !== undefined && value !== null && value !== "") params.set(key, value);
  }
  return api(`/api/media?${params}`);
}

function fetchAlbumPage() {
  const params = new URLSearchParams({
    limit: String(state.pagedList.limit),
    offset: String(state.pagedList.offset),
    sort: currentListSort("albums"),
  });
  return api(`/api/albums?${params}`);
}

function listLoadMoreId(mode) {
  return mode === "series" ? "series-load-more" : "library-load-more";
}

function updateListLoadMore(mode) {
  const node = el(listLoadMoreId(mode));
  if (!node) return;
  const active = state.pagedList.mode === mode;
  const visible = active && (state.pagedList.loading || !state.pagedList.done);
  node.classList.toggle("hidden", !visible);
  node.textContent = state.pagedList.loading ? "Loading more..." : "";
}

function observeListLoadMore(mode) {
  disconnectListObserver();
  if (state.pagedList.mode !== mode || state.pagedList.done || state.pagedList.loading) return;
  const target = el(listLoadMoreId(mode));
  if (!target) return;
  if (!listObserver) {
    listObserver = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return;
      if (state.view === "series") {
        loadNextSeriesPage().catch((error) => showToast("Series failed to load", error.message, 8000));
      } else if (state.view === "library") {
        loadNextLibraryPage().catch((error) => showToast("Library failed to load", error.message, 8000));
      }
    }, { rootMargin: "640px 0px" });
  }
  listObserver.observe(target);
}

function disconnectListObserver() {
  if (listObserver) listObserver.disconnect();
}

function renderActiveFilters() {
  const container = el("active-filters");
  container.innerHTML = "";
  const filters = Object.entries(state.filters).filter(([, value]) => value !== undefined && value !== null && value !== "");
  container.classList.toggle("hidden", filters.length === 0);
  if (!filters.length) return;
  for (const [key, value] of filters) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.innerHTML = `<span>${escapeHtml(labelForFilter(key))}: ${escapeHtml(value)}</span><i data-lucide="x"></i>`;
    chip.addEventListener("click", async () => {
      delete state.filters[key];
      await loadMedia();
    });
    container.appendChild(chip);
  }
  const clear = document.createElement("button");
  clear.type = "button";
  clear.innerHTML = '<i data-lucide="filter-x"></i><span>Clear</span>';
  clear.addEventListener("click", async () => {
    state.filters = {};
    await loadMedia();
  });
  container.appendChild(clear);
  icons();
}

function renderMediaList(gridId, emptyId, items) {
  const grid = el(gridId);
  grid.innerHTML = "";
  grid.appendChild(aiRecommendTile({ mediaKind: state.kind === "music" ? "music" : "movie" }));
  appendMediaList(gridId, emptyId, items, items.length);
}

function prepareLibraryGrid(mode) {
  const grid = el("grid");
  grid.innerHTML = "";
  grid.appendChild(aiRecommendTile({ album: mode === "albums", mediaKind: state.kind === "music" ? "music" : "movie" }));
  el("empty").classList.add("hidden");
  renderListControls("library-list-controls", mode, 0, 0);
  icons();
}

function renderAlbumList(gridId, emptyId, albums) {
  const grid = el(gridId);
  grid.innerHTML = "";
  grid.appendChild(aiRecommendTile({ album: true, mediaKind: "music" }));
  appendAlbumList(gridId, emptyId, albums, albums.length);
}

function appendMediaList(gridId, emptyId, items, loadedCount = items.length) {
  const grid = el(gridId);
  el(emptyId).classList.toggle("hidden", loadedCount > 0);
  for (const item of items) {
    grid.appendChild(mediaCard(item, () => openMediaItem(item)));
  }
  icons();
}

function appendAlbumList(gridId, emptyId, albums, loadedCount = albums.length) {
  const grid = el(gridId);
  el(emptyId).classList.toggle("hidden", loadedCount > 0);
  for (const album of albums) {
    grid.appendChild(albumCard(album));
  }
  icons();
}

function aiRecommendTile(options = {}) {
  const mediaKind = options.mediaKind || "movie";
  const meta = aiRecommendationKindMeta(mediaKind);
  const card = interactiveCard(() => openAiRecommendDialog(mediaKind));
  card.classList.add("ai-recommend-tile");
  if (options.album) card.classList.add("album-card");
  card.setAttribute("aria-label", "Get an AI recommendation");
  card.innerHTML = `
    <div class="poster ${options.album ? "album-poster " : ""}ai-recommend-poster">
      <i data-lucide="sparkles"></i>
    </div>
    <div class="card-copy">
      <strong>AI recommend</strong>
      <span>${escapeHtml(meta.tileText)}</span>
    </div>
  `;
  return card;
}

function renderMusicPlaylists(playlists) {
  const section = el("music-playlists");
  section.classList.remove("hidden");
  section.innerHTML = `
    <div class="section-heading list-heading">
      <h3>Playlists</h3>
      <div class="playlist-toolbar">
        <form id="music-playlist-form" class="inline-create music-playlist-create">
          <input id="music-playlist-name" placeholder="New playlist" maxlength="80" aria-label="New playlist name" />
          <button type="submit"><i data-lucide="plus"></i><span>Create</span></button>
        </form>
        <button id="music-ai-playlist" type="button" class="icon-button ai-list-open-button" title="AI playlist" aria-label="Create AI playlist">
          <i data-lucide="sparkles"></i>
        </button>
      </div>
    </div>
    <div class="playlist-grid"></div>
  `;
  section.querySelector("#music-playlist-form").addEventListener("submit", createMusicPlaylist);
  section.querySelector("#music-ai-playlist").addEventListener("click", () => openAiListDialog("music", { temporary: true }));
  const grid = section.querySelector(".playlist-grid");
  for (const playlist of playlists) {
    grid.appendChild(playlistCard(playlist));
  }
  if (!playlists.length) {
    grid.innerHTML = '<div class="empty compact-empty">No music playlists yet.</div>';
  }
  icons();
}

function playlistCard(playlist) {
  const card = document.createElement("article");
  card.className = `playlist-card${playlist.is_temporary ? " temporary-playlist" : ""}`;
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  const canDelete = !isDefaultList(playlist);
  card.innerHTML = `
    <span class="playlist-icon"><i data-lucide="${listIcon(playlist)}"></i></span>
    <span class="playlist-copy">
      <strong>${escapeHtml(playlist.name)}</strong>
      <small>${playlist.is_temporary ? '<span class="playlist-temp-label">Temporary</span>' : ""}<span>${escapeHtml(pluralize(playlist.item_count || 0, "track"))}</span></small>
    </span>
    <span class="playlist-actions">
      <button type="button" class="icon-button" data-action="play" title="Play playlist" aria-label="Play ${escapeHtml(playlist.name)}"><i data-lucide="play"></i></button>
      <button type="button" class="icon-button" data-action="shuffle" title="Shuffle playlist" aria-label="Shuffle ${escapeHtml(playlist.name)}"><i data-lucide="shuffle"></i></button>
      ${canDelete ? `<button type="button" class="icon-button danger-button" data-action="delete" title="Delete playlist" aria-label="Delete ${escapeHtml(playlist.name)}"><i data-lucide="trash-2"></i></button>` : ""}
    </span>
  `;
  card.addEventListener("click", (event) => {
    if (event.target instanceof Element && event.target.closest("button")) return;
    openMusicPlaylist(playlist.id);
  });
  card.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    openMusicPlaylist(playlist.id);
  });
  card.querySelector('[data-action="play"]').addEventListener("click", async (event) => {
    event.stopPropagation();
    const detail = await loadPlaylistDetail(playlist.id);
    const tracks = playlistTracks(detail);
    if (tracks.length) startMusicQueue(tracks, 0, false, detail.name);
  });
  card.querySelector('[data-action="shuffle"]').addEventListener("click", async (event) => {
    event.stopPropagation();
    const detail = await loadPlaylistDetail(playlist.id);
    const tracks = playlistTracks(detail);
    if (tracks.length) startMusicQueue(tracks, 0, true, detail.name);
  });
  const deleteButton = card.querySelector('[data-action="delete"]');
  if (deleteButton) {
    deleteButton.addEventListener("click", async (event) => {
      event.stopPropagation();
      await deleteList(playlist);
    });
  }
  return card;
}

async function createMusicPlaylist(event) {
  event.preventDefault();
  const input = el("music-playlist-name");
  const name = input.value.trim();
  if (!name) return;
  try {
    await createList(name, "listening");
    input.value = "";
    await loadNotifications({ silent: true });
    await loadMusicAlbums();
  } catch (error) {
    el("status-line").textContent = error.message;
  }
}

function mediaCard(item, onClick) {
  const card = interactiveCard(onClick);
  card.innerHTML = `
    <div class="poster">
      ${posterMarkup(item)}
      ${progressMarkup(item)}
      ${platformScoreBadge(item)}
      <button type="button" class="card-action recommend-action" title="Recommend" aria-label="Recommend ${escapeHtml(displayTitle(item))}">
        <i data-lucide="send"></i>
      </button>
    </div>
    ${mediaActionMenuMarkup("card-cleanup-menu")}
    <div class="card-copy">
      <strong>${escapeHtml(displayTitle(item))}</strong>
      <span>${escapeHtml(metaLine(item))}</span>
    </div>
  `;
  bindActionMenu(card, {
    download: () => downloadMediaItem(item),
    list: () => openListDialog(mediaListPayload(item)),
    cleanup: () => cleanupMediaItem(item, { card }),
  });
  card.querySelector(".recommend-action").addEventListener("click", (event) => {
    event.stopPropagation();
    openRecommendDialog(mediaRecommendationPayload(item));
  });
  return card;
}

async function refreshMediaCard(card, mediaId) {
  const updated = await api(`/api/media/${mediaId}`);
  if (!card?.isConnected) return updated;
  replaceCleanupCard(card, mediaCard(updated, () => openMediaItem(updated)));
  return updated;
}

function replaceCleanupCard(card, nextCard) {
  nextCard.classList.add("cleanup-complete-flash");
  card.replaceWith(nextCard);
  icons();
  window.setTimeout(() => nextCard.classList.remove("cleanup-complete-flash"), 1500);
  return nextCard;
}

function openMediaItem(item, options = {}) {
  if (!item?.id) return;
  if (["movie", "video"].includes(item.kind)) {
    openMediaDetail(item.id, options);
    return;
  }
  openPlayer(item.id, options);
}

async function openMediaById(id) {
  const item = await api(`/api/media/${id}`);
  openMediaItem(item);
}

async function openMediaDetail(id, playOptions = {}) {
  return withLoading("Loading movie details", async () => {
    const [item, progress, subtitles] = await Promise.all([
      api(`/api/media/${id}`),
      api(`/api/media/${id}/progress`),
      api(`/api/media/${id}/subtitles`).catch(() => ({ items: [] })),
    ]);
    renderMediaDetail(item, progress, subtitles.items || [], playOptions);
    el("media-detail-dialog").showModal();
    updateOverlayScrollLock();
    icons();
  });
}

function renderMediaDetail(item, progress, subtitles, playOptions = {}) {
  const content = el("media-detail-content");
  content.style.setProperty("--detail-art", `url("/api/media/${item.id}/art")`);
  const directorLine = item.directors?.length ? `Directed by ${item.directors.slice(0, 2).join(", ")}` : item.studio || "";
  const summary = item.summary || item.tagline || "No synopsis available yet.";
  const playLabel = progress?.position_seconds > 20 ? "Resume" : "Play";
  const playTooltip = playLabel === "Resume" ? "Resume from your last saved position" : "Start playback";
  content.innerHTML = `
    <div class="media-detail-top-actions">
      ${mediaActionMenuMarkup("detail-action-menu")}
      <button type="button" class="media-detail-close icon-button" data-action="close" data-tooltip="Close details" aria-label="Close"><i data-lucide="x"></i></button>
    </div>
    <div class="media-detail-copy">
      <div>
        <h2>${escapeHtml(item.title || "Untitled")}</h2>
        ${directorLine ? `<p class="media-detail-director">${escapeHtml(directorLine)}</p>` : ""}
      </div>
      <div class="media-detail-facts">${movieFactLine(item).map((part) => `<span>${escapeHtml(part)}</span>`).join("")}</div>
      ${movieGenreLine(item) ? `<p class="media-detail-genres">${escapeHtml(movieGenreLine(item))}</p>` : ""}
      ${ratingBadges(item)}
      ${userPreferenceControls(item, progress)}
      <div class="media-detail-actions">
        <button type="button" class="primary-play" data-action="play" data-tooltip="${escapeHtml(playTooltip)}"><i data-lucide="play"></i><span>${escapeHtml(playLabel)}</span></button>
        <button type="button" class="icon-button" data-action="watched" data-tooltip="Mark as watched" aria-label="Mark as watched"><i data-lucide="check-circle"></i></button>
        <button type="button" class="icon-button" data-action="recommend" data-tooltip="Recommend to friends" aria-label="Recommend to friends"><i data-lucide="send"></i></button>
      </div>
      <p class="media-detail-summary">${escapeHtml(summary)}</p>
      <dl class="media-detail-technical">
        ${movieTechnicalRows(item, subtitles).map(([key, value]) => `<div><dt>${escapeHtml(key)}</dt><dd>${escapeHtml(value)}</dd></div>`).join("")}
      </dl>
    </div>
  `;
  content.querySelector('[data-action="close"]').addEventListener("click", () => el("media-detail-dialog").close());
  content.querySelector('[data-action="play"]').addEventListener("click", () => {
    el("media-detail-dialog").close();
    openPlayer(item.id, playOptions);
  });
  content.querySelector('[data-action="save-rating"]').addEventListener("click", async () => {
    const value = content.querySelector('[data-field="user-rating"]').value;
    const updated = await api(`/api/media/${item.id}/preference`, {
      method: "PUT",
      body: JSON.stringify({ rating: value ? Number(value) : null }),
    });
    item.user_rating = updated.user_rating;
    item.user_seen = Boolean(updated.completed);
    renderMediaDetail(item, updated, subtitles, playOptions);
    showToast("Rating saved");
  });
  content.querySelector('[data-action="toggle-seen"]').addEventListener("click", async () => {
    const nextSeen = !Boolean(progress?.completed || item.user_seen);
    const updated = await api(`/api/media/${item.id}/preference`, {
      method: "PUT",
      body: JSON.stringify({ seen: nextSeen }),
    });
    item.user_rating = updated.user_rating;
    item.user_seen = Boolean(updated.completed);
    item.seen_at = updated.seen_at;
    renderMediaDetail(item, updated, subtitles, playOptions);
    showToast(nextSeen ? "Marked as seen" : "Marked as unseen");
  });
  content.querySelector('[data-action="recommend"]').addEventListener("click", () => openRecommendDialog(mediaRecommendationPayload(item)));
  bindActionMenu(content, {
    download: () => downloadMediaItem(item),
    list: () => openListDialog(mediaListPayload(item)),
    cleanup: async () => {
      const result = await cleanupMediaItem(item, { refresh: false });
      if (!result) return;
      const [updated, updatedProgress, updatedSubtitles] = await Promise.all([
        api(`/api/media/${item.id}`),
        api(`/api/media/${item.id}/progress`),
        api(`/api/media/${item.id}/subtitles`).catch(() => ({ items: [] })),
      ]);
      renderMediaDetail(updated, updatedProgress, updatedSubtitles.items || [], playOptions);
    },
  });
  content.querySelector('[data-action="watched"]').addEventListener("click", async () => {
    await api(`/api/media/${item.id}/progress`, {
      method: "PUT",
      body: JSON.stringify({
        position_seconds: Number(item.duration_seconds || progress?.duration_seconds || 0),
        duration_seconds: Number(item.duration_seconds || progress?.duration_seconds || 0) || null,
        event: "ended",
        completed: true,
      }),
    });
    el("media-detail-dialog").close();
    await loadCurrentView();
  });
  icons();
}

function userPreferenceControls(item, progress) {
  const rating = progress?.user_rating ?? item.user_rating ?? "";
  const seen = Boolean(progress?.completed || item.user_seen);
  return `
    <div class="user-preference-strip">
      <label>
        <span>Your score</span>
        <select data-field="user-rating" aria-label="Your score">
          <option value="">None</option>
          ${Array.from({ length: 10 }, (_, index) => {
            const value = index + 1;
            return `<option value="${value}" ${Number(rating) === value ? "selected" : ""}>${value}</option>`;
          }).join("")}
        </select>
      </label>
      <button type="button" data-action="save-rating"><i data-lucide="star"></i><span>Save score</span></button>
      <button type="button" class="${seen ? "active" : ""}" data-action="toggle-seen">
        <i data-lucide="${seen ? "eye" : "eye-off"}"></i><span>${seen ? "Seen" : "Mark seen"}</span>
      </button>
    </div>
  `;
}

function movieFactLine(item) {
  const parts = [];
  if (item.year) parts.push(String(item.year));
  if (item.duration_seconds) parts.push(formatRuntime(item.duration_seconds));
  if (item.content_rating) parts.push(item.content_rating);
  return parts;
}

function movieGenreLine(item) {
  const genres = item.genres?.length ? item.genres : item.tags || [];
  if (!genres.length) return "";
  if (genres.length <= 2) return genres.join(", ");
  return `${genres.slice(0, 2).join(", ")}, and more`;
}

function ratingBadges(item) {
  const ratings = normalizedRatings(item);
  if (!ratings.length) return "";
  return `
    <div class="rating-strip">
      ${ratings.slice(0, 4).map((rating) => `
        <span class="rating-pill ${escapeHtml(rating.kind || "critic")}" data-tooltip="${escapeHtml(ratingTooltip(rating))}" tabindex="0">
          <span class="rating-mark">${escapeHtml(ratingMark(rating))}</span>
          <strong>${escapeHtml(rating.percent != null ? `${rating.percent}%` : rating.value || "")}</strong>
          <small>${escapeHtml(ratingLabel(rating))}</small>
        </span>
      `).join("")}
    </div>
  `;
}

function normalizedRatings(item) {
  const external = Array.isArray(item.external_ratings) ? item.external_ratings.filter((rating) => rating?.value || rating?.percent != null) : [];
  if (external.length) return external.map((rating) => ({ ...rating, percent: rating.percent ?? parseRatingPercent(rating.value) }));
  const ratings = [];
  if (item.rating) ratings.push({ source: "Critic", kind: "critic", percent: Math.round(Number(item.rating) * 10) });
  if (item.audience_rating) ratings.push({ source: "Audience", kind: "audience", percent: Math.round(Number(item.audience_rating) * 10) });
  return ratings;
}

function parseRatingPercent(value) {
  const text = String(value || "").trim();
  if (text.endsWith("%")) return Number(text.slice(0, -1));
  const match = text.match(/^(\d+(?:\.\d+)?)\s*\/\s*(\d+(?:\.\d+)?)$/);
  if (!match) return null;
  const denominator = Number(match[2]);
  return denominator > 0 ? Math.round((Number(match[1]) / denominator) * 100) : null;
}

function ratingMark(rating) {
  const source = String(rating.source || "").toLowerCase();
  if (source.includes("tomato")) return "RT";
  if (source.includes("metacritic")) return "MC";
  if (source.includes("imdb")) return "IMDb";
  return rating.kind === "audience" ? "AUD" : "CRT";
}

function ratingLabel(rating) {
  return String(rating.source || (rating.kind === "audience" ? "Audience" : "Critic")).replace(/^Plex\s+/i, "");
}

function ratingTooltip(rating) {
  const label = ratingLabel(rating);
  const score = rating.percent != null ? `${rating.percent}%` : rating.value || "No score";
  return `${label} score: ${score}`;
}

function movieTechnicalRows(item, subtitles) {
  const rows = [];
  if (item.id) rows.push(["ID", `#${item.id}`]);
  if (item.height) rows.push(["Video", `${item.height}p${item.container ? ` (${String(item.container).toUpperCase()})` : ""}`]);
  else if (item.container) rows.push(["Video", String(item.container).toUpperCase()]);
  if (item.size_bytes) rows.push(["File", formatBytes(item.size_bytes)]);
  rows.push(["Subtitles", subtitles.length ? pluralize(subtitles.length, "track") : "Off"]);
  if (item.library) rows.push(["Library", item.library]);
  return rows;
}

function albumCard(album) {
  const folderHint = albumFolderHint(album);
  const card = interactiveCard(() => openAlbum(album));
  card.classList.add("album-card");
  card.innerHTML = `
    <div class="poster album-poster">
      ${album.art_media_id ? posterImageMarkup(album.art_media_id, "disc-3") : '<i data-lucide="disc-3"></i>'}
      <span class="poster-badge">${escapeHtml(pluralize(album.track_count || 0, "track"))}</span>
    </div>
    ${albumActionMenuMarkup("card-cleanup-menu album-cleanup-menu")}
    <div class="card-copy">
      <strong>${escapeHtml(album.album || "Unknown album")}</strong>
      <span>${escapeHtml(albumMetaLine(album))}</span>
      ${folderHint ? `<small class="album-folder-hint">${escapeHtml(folderHint)}</small>` : ""}
    </div>
  `;
  bindActionMenu(card, {
    download: () => downloadAlbum(album),
    cleanup: () => cleanupAlbum(album, { card }),
  });
  return card;
}

function interactiveCard(onClick) {
  const card = document.createElement("article");
  card.className = "media-card";
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.addEventListener("click", (event) => {
    if (isInteractiveTarget(event.target)) return;
    onClick();
  });
  card.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    if (isInteractiveTarget(event.target)) return;
    event.preventDefault();
    onClick();
  });
  return card;
}

function posterMarkup(item) {
  const fallback = item.kind === "music" ? "disc-3" : item.kind === "tv" ? "tv" : "film";
  return posterImageMarkup(item.id, fallback);
}

function posterImageMarkup(mediaId, fallback) {
  return `<img src="/api/media/${mediaId}/art" alt="" loading="lazy" onerror="handlePosterImageError(this, '${escapeHtml(fallback)}')" />`;
}

function handlePosterImageError(image, fallback) {
  const parent = image?.parentElement;
  if (!parent) return;
  image.remove();
  if (!parent.querySelector("svg, i")) {
    parent.insertAdjacentHTML("afterbegin", `<i data-lucide="${escapeHtml(fallback)}"></i>`);
  }
  icons();
}

function mediaListPayload(item) {
  return {
    item_type: "media",
    media_id: item.id,
    kind: item.kind,
    title: displayTitle(item),
    subtitle: metaLine(item),
  };
}

function mediaRecommendationPayload(item) {
  return {
    item_type: "media",
    media_id: item.id,
    kind: item.kind,
    title: displayTitle(item),
    subtitle: metaLine(item),
  };
}

function progressMarkup(item) {
  const duration = item.progress_duration_seconds || item.duration_seconds;
  if (!duration || !item.progress_seconds) return "";
  const percent = Math.max(0, Math.min(100, (item.progress_seconds / duration) * 100));
  return `<span class="progress-bar"><span style="width:${percent.toFixed(1)}%"></span></span>`;
}

function platformScoreBadge(item) {
  if (!["movie", "video"].includes(item.kind)) return "";
  const score = platformScore(item);
  if (!score) return "";
  return `<span class="platform-score" title="Platform score"><i data-lucide="star"></i>${escapeHtml(score)}</span>`;
}

function platformScore(item) {
  const ratings = normalizedRatings(item);
  const rating = ratings.find((entry) => entry.percent != null) || ratings[0];
  if (rating?.percent != null) return `${Math.round(Number(rating.percent))}%`;
  if (rating?.value) return String(rating.value);
  if (item.rating) return Number(item.rating).toFixed(1);
  return "";
}

function displayTitle(item) {
  if (item.kind === "tv" && item.show_title) {
    return `${formatEpisodeCode(item)} ${item.episode_title || item.title}`.trim();
  }
  return item.title;
}

function metaLine(item) {
  const parts = [];
  if (item.kind === "tv") {
    if (item.show_title) parts.push(item.show_title);
    if (item.year) parts.push(item.year);
    if (item.last_watched_at) parts.push(`Watched ${formatDate(item.last_watched_at)}`);
  } else if (item.kind === "music") {
    if (item.artist) parts.push(item.artist);
    if (item.album) parts.push(item.album);
    if (item.year) parts.push(item.year);
  } else {
    if (item.year) parts.push(item.year);
    if (item.content_rating) parts.push(item.content_rating);
    if (platformScore(item)) parts.push(`Platform ${platformScore(item)}`);
    if (item.genres?.length) parts.push(item.genres.slice(0, 2).join(", "));
    else if (item.tags?.length) parts.push(item.tags.slice(0, 2).join(", "));
  }
  parts.push(item.library);
  return parts.filter(Boolean).join(" · ");
}

function albumMetaLine(album) {
  const parts = [];
  if (album.artist) parts.push(album.artist);
  if (album.year) parts.push(album.year);
  return parts.join(" · ");
}

function albumFolderHint(album) {
  if (!album?.folder_title || album.folder_title === album.album) return "";
  return album.folder_title;
}

function clearLibraryDetail() {
  const detail = el("album-detail");
  if (detail) {
    detail.classList.add("hidden");
    detail.innerHTML = "";
  }
  el("library-view").classList.remove("has-detail");
}

async function openAlbum(album) {
  if (!album?.album) return;
  return withLoading("Loading album", async () => {
    const data = await loadAlbumDetail(album);
    renderAlbumDetail(data);
  });
}

function albumDetailParams(album) {
  const params = new URLSearchParams();
  if (album.id) params.set("album_id", album.id);
  params.set("artist", album.artist || "");
  params.set("album", album.album || "");
  if (Object.prototype.hasOwnProperty.call(album, "folder_key")) params.set("folder_key", album.folder_key || "");
  return params;
}

function loadAlbumDetail(album) {
  return api(`/api/albums/detail?${albumDetailParams(album)}`);
}

async function cleanupAlbum(album, options = {}) {
  if (!album?.album) return null;
  try {
    const detail = album.tracks?.length ? album : await loadAlbumDetail(album);
    const ids = mediaIdsFromItems(detail.tracks || []);
    const card = options.card || null;
    return cleanupMediaIds(ids, detail.album || album.album || "album", {
      batchSize: 16,
      onStart: () => {
        card?.classList.add("is-cleanup-running");
      },
      onComplete: async (result) => {
        card?.classList.remove("is-cleanup-running");
        const refreshed = card?.isConnected || options.refreshDetail
          ? await loadAlbumDetail(albumFromCleanupResult(result, detail))
          : null;
        if (card?.isConnected && refreshed) replaceCleanupCard(card, albumCard(refreshed));
        if (options.refreshDetail && refreshed) renderAlbumDetail(refreshed);
      },
      onError: () => {
        card?.classList.remove("is-cleanup-running");
      },
    });
  } catch (error) {
    showToast("Cleanup failed", error.message, 9000);
    return null;
  }
}

function albumFromCleanupResult(result, fallback = {}) {
  const track = (result?.items || []).find((item) => item?.kind === "music" && item.album_id && item.album);
  if (!track) return fallback;
  return {
    id: track.album_id,
    artist: track.artist || fallback.artist || "",
    album: track.album || fallback.album || "",
    folder_key: track.parent_title || fallback.folder_key || "",
  };
}

async function downloadAlbum(album) {
  if (!album?.album) return;
  try {
    const detail = album.tracks?.length ? album : await loadAlbumDetail(album);
    downloadMediaItems(detail.tracks || [], detail.album || album.album || "album");
  } catch (error) {
    showToast("Download failed", error.message, 9000);
  }
}

async function showAlbumDetail(album) {
  if (!album?.album) return;
  const musicNav = document.querySelector('.nav[data-kind="music"]');
  if (musicNav) activateNav(musicNav);
  state.view = "library";
  state.kind = "music";
  state.filters = {};
  state.query = "";
  state.activeSeriesTitle = null;
  clearHeaderSearch();
  el("view-title").textContent = "Music";
  updateRoute();
  await loadCurrentView();
  await openAlbum(album);
}

async function loadPlaylistDetail(listId) {
  return api(`/api/lists/${listId}?limit=500`);
}

async function openMusicPlaylist(listId) {
  return withLoading("Loading playlist", async () => {
    const data = await loadPlaylistDetail(listId);
    renderMusicPlaylistDetail(data);
  });
}

function playlistTracks(list) {
  return (list.items || [])
    .map((item) => item.media)
    .filter((media) => media?.id && media.kind === "music");
}

function renderMusicPlaylistDetail(playlist) {
  const detail = el("album-detail");
  const tracks = playlistTracks(playlist);
  el("library-view").classList.add("has-detail");
  detail.classList.remove("hidden");
  detail.innerHTML = `
    <div class="collection-detail-hero">
      <div class="collection-art">
        <i data-lucide="headphones"></i>
      </div>
      <div class="collection-copy">
        <span>Playlist</span>
        <h3>${escapeHtml(playlist.name || "Playlist")}</h3>
        <p>${escapeHtml(pluralize(tracks.length, "track"))}</p>
        <div class="collection-actions">
          <button type="button" data-action="play"><i data-lucide="play"></i><span>Play</span></button>
          <button type="button" data-action="shuffle"><i data-lucide="shuffle"></i><span>Shuffle</span></button>
        </div>
      </div>
    </div>
    <div class="member-list"></div>
  `;
  detail.querySelector('[data-action="play"]').disabled = !tracks.length;
  detail.querySelector('[data-action="shuffle"]').disabled = !tracks.length;
  detail.querySelector('[data-action="play"]').addEventListener("click", () => {
    if (tracks.length) startMusicQueue(tracks, 0, false, playlist.name);
  });
  detail.querySelector('[data-action="shuffle"]').addEventListener("click", () => {
    if (tracks.length) startMusicQueue(tracks, 0, true, playlist.name);
  });
  const list = detail.querySelector(".member-list");
  tracks.forEach((track, index) => {
    list.appendChild(trackRow(track, index, tracks, playlist.name));
  });
  if (!tracks.length) {
    list.innerHTML = '<div class="muted-row">No music tracks in this playlist.</div>';
  }
  icons();
}

function renderAlbumDetail(album) {
  const detail = el("album-detail");
  el("library-view").classList.add("has-detail");
  detail.classList.remove("hidden");
  const firstTrack = album.tracks?.[0];
  const multiDisc = (album.disc_count || 1) > 1;
  const folderHint = albumFolderHint(album);
  detail.innerHTML = `
    <div class="collection-detail-hero">
      <div class="collection-art">
        ${album.art_media_id ? posterImageMarkup(album.art_media_id, "disc-3") : '<i data-lucide="disc-3"></i>'}
      </div>
      <div class="collection-copy">
        <span>Album</span>
        <h3>${escapeHtml(album.album || "Unknown album")}</h3>
        <p>${escapeHtml(albumMetaLine(album))}</p>
        ${folderHint ? `<small class="album-folder-hint">${escapeHtml(folderHint)}</small>` : ""}
        <div class="collection-actions">
          <button type="button" data-action="play"><i data-lucide="play"></i><span>Play</span></button>
          <button type="button" data-action="shuffle"><i data-lucide="shuffle"></i><span>Shuffle</span></button>
          ${albumActionMenuMarkup("collection-action-menu")}
        </div>
      </div>
    </div>
    <div class="member-list"></div>
  `;
  const play = detail.querySelector('[data-action="play"]');
  const shuffle = detail.querySelector('[data-action="shuffle"]');
  play.disabled = !firstTrack;
  shuffle.disabled = !firstTrack;
  play.addEventListener("click", () => {
    if (firstTrack) startMusicQueue(album.tracks || [], 0, false, album.album);
  });
  shuffle.addEventListener("click", () => {
    if (firstTrack) startMusicQueue(album.tracks || [], 0, true, album.album);
  });
  bindActionMenu(detail, {
    download: () => downloadAlbum(album),
    cleanup: () => cleanupAlbum(album, { refreshDetail: true }),
  });
  const list = detail.querySelector(".member-list");
  (album.tracks || []).forEach((track, index) => {
    list.appendChild(trackRow({ ...track, display_disc: multiDisc }, index, album.tracks || [], album.album));
  });
  icons();
}

function trackRow(track, index, queueItems = null, source = "") {
  const row = document.createElement("div");
  row.className = "member-row track-row";
  row.tabIndex = 0;
  row.setAttribute("role", "button");
  const trackNumber = String(track.track || index + 1).padStart(2, "0");
  const indexLabel = track.display_disc && track.disc_number ? `D${track.disc_number} · ${trackNumber}` : trackNumber;
  const playTrack = () => startMusicQueue(queueItems || [track], index, false, source || track.album || track.artist || "Music");
  row.innerHTML = `
    <span class="member-index">${escapeHtml(indexLabel)}</span>
    <span class="member-copy">
      <strong>${escapeHtml(track.title)}</strong>
      <small>${escapeHtml(track.duration_seconds ? formatDuration(track.duration_seconds) : metaLine(track))}</small>
    </span>
    <span class="member-actions">
      <button type="button" class="icon-button" data-action="list" title="Add to list" aria-label="Add ${escapeHtml(track.title)} to list">
        <i data-lucide="list-plus"></i>
      </button>
      <button type="button" class="icon-button" data-action="play" title="Play track" aria-label="Play ${escapeHtml(track.title)}">
        <i data-lucide="play"></i>
      </button>
    </span>
  `;
  row.addEventListener("click", (event) => {
    if (isInteractiveTarget(event.target)) return;
    playTrack();
  });
  row.addEventListener("keydown", (event) => {
    if (isInteractiveTarget(event.target)) return;
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    playTrack();
  });
  row.querySelector('[data-action="list"]').addEventListener("click", (event) => {
    event.stopPropagation();
    openListDialog(mediaListPayload(track));
  });
  row.querySelector('[data-action="play"]').addEventListener("click", (event) => {
    event.stopPropagation();
    playTrack();
  });
  return row;
}

async function loadCatalog() {
  return withLoading("Loading catalog", async () => {
    const catalog = await api("/api/catalog");
    renderCatalog(catalog);
  });
}

function renderCatalog(catalog) {
  const summary = el("catalog-summary");
  const kinds = new Map(catalog.kinds.map((item) => [item.name, item.count]));
  const movieLikeCount = (kinds.get("movie") || 0) + (kinds.get("video") || 0);
  summary.innerHTML = `
    ${catalogMetric("box", catalog.total, "Total items")}
    ${catalogMetric("film", movieLikeCount, "Movies")}
    ${catalogMetric("tv", kinds.get("tv") || 0, "Episodes")}
    ${catalogMetric("music", kinds.get("music") || 0, "Tracks")}
  `;
  const sections = el("catalog-sections");
  sections.innerHTML = "";
  [
    ["Genres", "Drama, action, comedy, and other movie tags.", "shapes", "genre", catalog.genres],
    ["Tags", "Your custom and imported tags.", "tag", "tag", catalog.tags],
    ["Collections", "Grouped movies and library collections.", "layers-3", "collection", catalog.collections],
    ["Series", "Shows detected from TV folders.", "tv", "show", catalog.shows],
    ["Years", "Release years across the whole library.", "calendar", "year", catalog.years],
    ["Libraries", "Physical or mounted library roots.", "folder", "library", catalog.libraries],
    ["Artists", "Music artists found in audio metadata.", "mic-2", "artist", catalog.artists],
    ["Albums", "Albums grouped from tracks.", "disc-3", "album", catalog.albums],
  ].forEach(([title, description, icon, field, items]) => sections.appendChild(catalogSection(title, description, icon, field, items)));
  icons();
}

function catalogMetric(icon, count, label) {
  return `
    <div class="metric catalog-metric">
      <span class="metric-icon"><i data-lucide="${icon}"></i></span>
      <span>
        <strong>${escapeHtml(formatNumber(count))}</strong>
        <small>${escapeHtml(label)}</small>
      </span>
    </div>
  `;
}

function catalogSection(title, description, icon, field, items) {
  const section = document.createElement("section");
  section.className = "catalog-section";
  section.innerHTML = `
    <div class="catalog-section-heading">
      <span><i data-lucide="${icon}"></i></span>
      <div>
        <h3>${escapeHtml(title)}</h3>
        <p>${escapeHtml(description)}</p>
      </div>
    </div>
  `;
  const chips = document.createElement("div");
  chips.className = "catalog-chips";
  for (const item of items.slice(0, 48)) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.innerHTML = `<span>${escapeHtml(item.name)}</span><small>${escapeHtml(formatCompactCount(item.count))}</small>`;
    chip.addEventListener("click", () => applyCatalogFilter(field, item.name));
    chips.appendChild(chip);
  }
  if (!items.length) chips.innerHTML = '<span class="muted">None</span>';
  section.appendChild(chips);
  return section;
}

async function applyCatalogFilter(field, value) {
  document.querySelectorAll(".nav").forEach((nav) => nav.classList.remove("active"));
  state.view = "library";
  state.kind = "all";
  state.filters = { [field]: value };
  state.query = "";
  state.activeSeriesTitle = null;
  clearHeaderSearch();
  el("view-title").textContent = "Filtered";
  updateRoute();
  await loadCurrentView();
}

async function showNewMovies() {
  const moviesNav = document.querySelector('.nav[data-kind="movie"]');
  if (moviesNav) activateNav(moviesNav);
  state.view = "library";
  state.kind = "movie";
  state.filters = { added_within_days: 7 };
  state.query = "";
  state.activeSeriesTitle = null;
  clearHeaderSearch();
  el("view-title").textContent = "New Movies";
  updateRoute();
  await loadCurrentView();
}

async function loadSeries() {
  return withLoading(state.query ? "Searching series" : "Loading series", async () => {
    resetPagedList("series");
    state.series = [];
    prepareSeriesGrid();
    el("series-detail").classList.add("hidden");
    el("series-view").classList.remove("has-detail");
    await loadNextSeriesPage();
  });
}

function prepareSeriesGrid() {
  const grid = el("series-grid");
  grid.innerHTML = "";
  grid.appendChild(aiRecommendTile({ mediaKind: "series" }));
  el("series-empty").classList.add("hidden");
  renderListControls("series-list-controls", "series", 0, 0);
  icons();
}

async function loadNextSeriesPage() {
  if (state.view !== "series" || state.pagedList.mode !== "series" || state.pagedList.loading || state.pagedList.done) return;
  const token = state.pagedList.token;
  state.pagedList.loading = true;
  updateListLoadMore("series");
  try {
    const data = await fetchSeriesPage();
    if (state.pagedList.token !== token || state.view !== "series") return;
    const items = data.items || [];
    state.pagedList.total = Number(data.total || 0);
    state.pagedList.offset += items.length;
    state.pagedList.done = !items.length || state.pagedList.offset >= state.pagedList.total || items.length < state.pagedList.limit;
    state.series.push(...items);
    appendSeriesList(items, state.series.length);
    renderListControls("series-list-controls", "series", state.series.length, state.pagedList.total);
  } finally {
    if (state.pagedList.token === token && state.view === "series" && state.pagedList.mode === "series") {
      state.pagedList.loading = false;
      updateListLoadMore("series");
      observeListLoadMore("series");
    }
  }
}

function fetchSeriesPage() {
  const params = new URLSearchParams({
    limit: String(state.pagedList.limit),
    offset: String(state.pagedList.offset),
    sort: currentListSort("series"),
  });
  if (state.query) params.set("q", state.query);
  return api(`/api/series?${params}`);
}

function appendSeriesList(items, loadedCount = items.length) {
  const grid = el("series-grid");
  el("series-empty").classList.toggle("hidden", loadedCount > 0);
  for (const show of items) {
    grid.appendChild(seriesCard(show));
  }
  icons();
}

function seriesCard(show) {
  const card = interactiveCard(() => openSeries(show.show_title));
  card.innerHTML = `
    <div class="poster">
      ${posterImageMarkup(show.art_media_id, "tv")}
      <button type="button" class="card-action recommend-action" title="Recommend series" aria-label="Recommend ${escapeHtml(show.show_title)}">
        <i data-lucide="send"></i>
      </button>
    </div>
    ${seriesActionMenuMarkup("card-cleanup-menu")}
    <div class="card-copy">
      <strong>${escapeHtml(show.show_title)}</strong>
      <span>${escapeHtml(seriesMetaLine(show))}</span>
    </div>
  `;
  bindActionMenu(card, {
    download: () => downloadSeries(show),
    list: () => openListDialog(seriesListPayload(show)),
    cleanup: () => cleanupSeries(show, { card }),
  });
  card.querySelector(".recommend-action").addEventListener("click", (event) => {
    event.stopPropagation();
    openRecommendDialog(seriesRecommendationPayload(show));
  });
  return card;
}

async function openSeries(showTitle, options = {}) {
  state.activeSeriesTitle = showTitle;
  if (options.updateRoute !== false) updateRoute();
  return withLoading("Loading episodes", async () => {
    const data = await loadSeriesDetail(showTitle);
    const detail = el("series-detail");
    el("series-view").classList.add("has-detail");
    detail.classList.remove("hidden");
    detail.innerHTML = `
      <div class="collection-detail-hero">
        <div class="collection-art">
          ${data.art_media_id ? posterImageMarkup(data.art_media_id, "tv") : '<i data-lucide="tv"></i>'}
        </div>
        <div class="collection-copy">
          <span>Series</span>
          <h3>${escapeHtml(data.show_title)}</h3>
          <p>${escapeHtml(seriesMetaLine(data))}</p>
          <div class="collection-actions">
            <button type="button" data-action="recommend"><i data-lucide="send"></i><span>Recommend</span></button>
            ${seriesActionMenuMarkup("collection-action-menu")}
          </div>
        </div>
      </div>
    `;
    detail.querySelector('[data-action="recommend"]').addEventListener("click", () => {
      openRecommendDialog(seriesRecommendationPayload(data));
    });
    bindActionMenu(detail, {
      download: () => downloadSeries(data),
      list: () => openListDialog(seriesListPayload(data)),
      cleanup: () => cleanupSeries(data, { refreshDetail: true }),
    });
    const episodeQueue = (data.seasons || []).flatMap((season) => season.episodes || []);
    for (const season of data.seasons) {
      const section = document.createElement("section");
      section.className = "season-section";
      section.innerHTML = `<h4>Season ${season.season_number || "Unknown"}</h4>`;
      const list = document.createElement("div");
      list.className = "member-list episode-list";
      for (const episode of season.episodes) {
        const queueIndex = episodeQueue.findIndex((item) => Number(item.id) === Number(episode.id));
        list.appendChild(episodeRow(episode, episodeQueue, queueIndex, data.show_title || showTitle));
      }
      section.appendChild(list);
      detail.appendChild(section);
    }
    icons();
  });
}

function loadSeriesDetail(showTitle) {
  return api(`/api/series/${encodeURIComponent(showTitle)}`);
}

function seriesEpisodeIds(series) {
  return mediaIdsFromItems((series.seasons || []).flatMap((season) => season.episodes || []));
}

async function cleanupSeries(series, options = {}) {
  const showTitle = series?.show_title;
  if (!showTitle) return null;
  try {
    const detail = series.seasons?.length ? series : await loadSeriesDetail(showTitle);
    const card = options.card || null;
    return cleanupMediaIds(seriesEpisodeIds(detail), detail.show_title || showTitle, {
      batchSize: 16,
      onStart: () => {
        card?.classList.add("is-cleanup-running");
      },
      onComplete: async (result) => {
        card?.classList.remove("is-cleanup-running");
        const nextTitle = seriesTitleFromCleanupResult(result, detail.show_title || showTitle);
        const refreshed = card?.isConnected ? await loadSeriesDetail(nextTitle) : null;
        if (card?.isConnected && refreshed) replaceCleanupCard(card, seriesCard(refreshed));
        if (options.refreshDetail) await openSeries(nextTitle, { updateRoute: false });
      },
      onError: () => {
        card?.classList.remove("is-cleanup-running");
      },
    });
  } catch (error) {
    showToast("Cleanup failed", error.message, 9000);
    return null;
  }
}

function seriesTitleFromCleanupResult(result, fallback) {
  const item = (result?.items || []).find((entry) => entry?.kind === "tv" && entry.show_title);
  return item?.show_title || fallback;
}

async function downloadSeries(series) {
  const showTitle = series?.show_title;
  if (!showTitle) return;
  try {
    const detail = series.seasons?.length ? series : await loadSeriesDetail(showTitle);
    const episodes = (detail.seasons || []).flatMap((season) => season.episodes || []);
    downloadMediaItems(episodes, detail.show_title || showTitle);
  } catch (error) {
    showToast("Download failed", error.message, 9000);
  }
}

function episodeRow(episode, queueItems = [], queueIndex = -1, queueSource = "") {
  const row = document.createElement("div");
  row.className = "member-row episode-row";
  row.tabIndex = 0;
  row.setAttribute("role", "button");
  const title = episode.episode_title || episode.title || "Episode";
  const playEpisode = () => openPlayer(episode.id, {
    queueItems,
    queueIndex,
    queueSource: queueSource || episode.show_title || "Series",
  });
  row.innerHTML = `
    <span class="member-index">${escapeHtml(formatEpisodeCode(episode))}</span>
    <span class="member-copy">
      <strong>${escapeHtml(title)}</strong>
      <small>${escapeHtml(metaLine(episode))}</small>
    </span>
    <span class="member-actions">
      <button type="button" class="icon-button" data-action="list" title="Add episode to list" aria-label="Add ${escapeHtml(title)} to list">
        <i data-lucide="list-plus"></i>
      </button>
      <button type="button" class="icon-button" data-action="play" title="Play episode" aria-label="Play ${escapeHtml(title)}">
        <i data-lucide="play"></i>
      </button>
    </span>
  `;
  row.addEventListener("click", (event) => {
    if (isInteractiveTarget(event.target)) return;
    playEpisode();
  });
  row.addEventListener("keydown", (event) => {
    if (isInteractiveTarget(event.target)) return;
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    playEpisode();
  });
  row.querySelector('[data-action="list"]').addEventListener("click", (event) => {
    event.stopPropagation();
    openListDialog(mediaListPayload(episode));
  });
  row.querySelector('[data-action="play"]').addEventListener("click", (event) => {
    event.stopPropagation();
    playEpisode();
  });
  return row;
}

async function showSeriesDetail(showTitle) {
  if (!showTitle) return;
  const seriesNav = document.querySelector('.nav[data-view="series"]');
  if (seriesNav) activateNav(seriesNav);
  state.view = "series";
  state.kind = "all";
  state.filters = {};
  state.query = "";
  state.activeSeriesTitle = showTitle;
  clearHeaderSearch();
  el("view-title").textContent = "Series";
  updateRoute();
  await loadCurrentView();
}

function seriesListPayload(show) {
  return {
    item_type: "series",
    show_title: show.show_title,
    kind: "series",
    title: show.show_title,
    subtitle: seriesMetaLine(show),
  };
}

function seriesRecommendationPayload(show) {
  return {
    item_type: "series",
    show_title: show.show_title,
    kind: "series",
    title: show.show_title,
    subtitle: seriesMetaLine(show),
  };
}

function musicTracks(items) {
  return (items || []).filter((item) => item?.id && item.kind === "music");
}

function playbackQueueItems(items) {
  return (items || []).filter((item) => item?.id && item.kind !== "music");
}

function setPlaybackQueue(item, options = {}) {
  if (!item || item.kind === "music") {
    state.playbackQueue = { items: [], index: -1, source: "" };
    return;
  }
  const items = playbackQueueItems(options.queueItems);
  if (!items.length) {
    state.playbackQueue = { items: [item], index: 0, source: "" };
    return;
  }
  const requestedIndex = Number(options.queueIndex);
  const matchedIndex = items.findIndex((queueItem) => Number(queueItem.id) === Number(item.id));
  const index = Number.isInteger(requestedIndex) && requestedIndex >= 0 && requestedIndex < items.length
    ? requestedIndex
    : Math.max(0, matchedIndex);
  state.playbackQueue = {
    items,
    index,
    source: options.queueSource || "",
  };
}

function currentPlaybackQueueIndex() {
  if (state.selected?.kind === "music") return currentQueueTrackIndex();
  if (!state.selected?.id) return -1;
  const matchedIndex = state.playbackQueue.items.findIndex((item) => Number(item.id) === Number(state.selected.id));
  return matchedIndex >= 0 ? matchedIndex : state.playbackQueue.index;
}

async function playPlaybackQueueIndex(index, startFresh = true) {
  const items = state.playbackQueue.items;
  if (index < 0 || index >= items.length) return;
  const player = currentPlayerElement();
  if (player && state.selected?.kind !== "music" && !Number.isNaN(player.currentTime)) {
    await savePlaybackProgress("skip", player);
  }
  state.playbackQueue.index = index;
  await openPlayer(items[index].id, {
    queueItems: items,
    queueIndex: index,
    queueSource: state.playbackQueue.source,
    startFresh,
  });
}

async function playNextPlaybackItem() {
  if (state.selected?.kind === "music") {
    await playNextMusicTrack();
    return;
  }
  const index = currentPlaybackQueueIndex();
  if (index < 0 || index >= state.playbackQueue.items.length - 1) return;
  await playPlaybackQueueIndex(index + 1);
}

async function playPreviousPlaybackItem() {
  if (state.selected?.kind === "music") {
    await playPreviousMusicTrack();
    return;
  }
  const player = currentPlayerElement();
  if (player && player.currentTime > 5) {
    player.currentTime = 0;
    return;
  }
  const index = currentPlaybackQueueIndex();
  if (index <= 0) return;
  await playPlaybackQueueIndex(index - 1);
}

function shuffledTracks(items, startIndex = 0) {
  const tracks = musicTracks(items);
  if (!tracks.length) return [];
  const selected = tracks[Math.max(0, Math.min(startIndex, tracks.length - 1))];
  const rest = tracks.filter((track) => track.id !== selected.id);
  for (let index = rest.length - 1; index > 0; index -= 1) {
    const swapIndex = Math.floor(Math.random() * (index + 1));
    [rest[index], rest[swapIndex]] = [rest[swapIndex], rest[index]];
  }
  return [selected, ...rest];
}

function startMusicQueue(items, index = 0, shuffle = false, source = "Music") {
  const originalItems = musicTracks(items);
  if (!originalItems.length) return;
  const safeIndex = Math.max(0, Math.min(index, originalItems.length - 1));
  const queueItems = shuffle ? shuffledTracks(originalItems, safeIndex) : [...originalItems];
  state.musicQueue = {
    items: queueItems,
    originalItems,
    index: shuffle ? 0 : safeIndex,
    shuffle,
    source,
  };
  openPlayer(queueItems[state.musicQueue.index].id, { preserveMusicQueue: true, startFresh: true });
}

function currentQueueTrackIndex() {
  if (!state.selected?.id) return -1;
  return state.musicQueue.items.findIndex((item) => Number(item.id) === Number(state.selected.id));
}

async function playMusicQueueIndex(index, startFresh = true) {
  if (index < 0 || index >= state.musicQueue.items.length) return;
  const player = currentPlayerElement();
  if (player && state.selected?.kind === "music" && !Number.isNaN(player.currentTime)) {
    await savePlaybackProgress("skip", player);
  }
  state.musicQueue.index = index;
  await openPlayer(state.musicQueue.items[index].id, { preserveMusicQueue: true, startFresh });
}

async function playNextMusicTrack() {
  const index = currentQueueTrackIndex();
  if (index < 0 || index >= state.musicQueue.items.length - 1) return;
  await playMusicQueueIndex(index + 1);
}

async function playPreviousMusicTrack() {
  const player = currentPlayerElement();
  if (player && player.currentTime > 5) {
    player.currentTime = 0;
    return;
  }
  const index = currentQueueTrackIndex();
  if (index <= 0) return;
  await playMusicQueueIndex(index - 1);
}

function toggleMusicShuffle() {
  if (!state.selected?.id || !state.musicQueue.items.length) return;
  const currentId = state.selected.id;
  const originalItems = state.musicQueue.originalItems.length ? state.musicQueue.originalItems : state.musicQueue.items;
  const currentOriginalIndex = Math.max(0, originalItems.findIndex((item) => item.id === currentId));
  const shuffle = !state.musicQueue.shuffle;
  const queueItems = shuffle ? shuffledTracks(originalItems, currentOriginalIndex) : [...originalItems];
  state.musicQueue = {
    items: queueItems,
    originalItems,
    index: Math.max(0, queueItems.findIndex((item) => item.id === currentId)),
    shuffle,
    source: state.musicQueue.source || "Music",
  };
  renderMusicPlayerControls();
}

async function handlePlaybackEnded(player) {
  await savePlaybackProgress("ended", player);
  if (state.selected?.kind !== "music") {
    const index = currentPlaybackQueueIndex();
    if (index >= 0 && index < state.playbackQueue.items.length - 1) {
      state.playbackQueue.index = index + 1;
      await openPlayer(state.playbackQueue.items[state.playbackQueue.index].id, {
        queueItems: state.playbackQueue.items,
        queueIndex: state.playbackQueue.index,
        queueSource: state.playbackQueue.source,
        startFresh: true,
      });
    }
    return;
  }
  const index = currentQueueTrackIndex();
  if (index >= 0 && index < state.musicQueue.items.length - 1) {
    state.musicQueue.index = index + 1;
    await openPlayer(state.musicQueue.items[state.musicQueue.index].id, { preserveMusicQueue: true, startFresh: true });
  }
}

async function openPlayer(id, options = {}) {
  const [item, progress] = await Promise.all([api(`/api/media/${id}`), api(`/api/media/${id}/progress`)]);
  restorePlayerElements();
  state.selected = item;
  state.selectedProgress = progress;
  state.lastProgressSentAt = 0;
  state.playbackStarted = false;
  state.playerOpen = true;
  state.playerMinimized = false;
  state.closingPlayer = false;
  state.startFreshPlayback = Boolean(options.startFresh);
  state.playerStageHover = false;
  state.selectedSubtitleId = null;
  state.selectedAudioTrackIndex = defaultAudioTrackIndex(item);
  state.playbackMode = "direct";
  clearPlayerStageClickTimer();
  setPlaybackQueue(item, options);
  if (item.kind === "music") {
    const existingIndex = state.musicQueue.items.findIndex((track) => track.id === item.id);
    if (options.preserveMusicQueue && existingIndex >= 0) {
      state.musicQueue.index = existingIndex;
    } else if (existingIndex >= 0) {
      state.musicQueue.index = existingIndex;
    } else {
      state.musicQueue = {
        items: [item],
        originalItems: [item],
        index: 0,
        shuffle: false,
        source: item.album || item.artist || "Music",
      };
    }
  }
  renderResumeBar(state.currentPlayback);
  el("player-title").textContent = displayTitle(item);
  el("player-meta").textContent = metaLine(item);
  el("bar-title").textContent = displayTitle(item);
  el("bar-meta").textContent = metaLine(item);
  el("subtitle-dialog-subtitle").textContent = displayTitle(item);
  renderAudioStage(item);
  renderAudioTrackSelector(item);
  el("subtitle-languages").value = "en,pl";
  el("subtitle-results").innerHTML = "";
  el("subtitle-search-state").textContent = "";
  el("subtitle-provider-status").textContent = "";
  updateSubtitleSidebar();
  el("video-player").classList.toggle("hidden", item.kind === "music");
  el("audio-player").classList.toggle("hidden", item.kind !== "music");
  el("hls-play").classList.toggle("hidden", item.kind === "music");
  toggleSubtitleTools(item.kind !== "music");
  renderMetadata(item);
  renderMusicPlayerControls();
  updateCustomPlayerBar();
  await renderSubtitles();
  showPlayerDialog();
  startDirectPlayback();
  icons();
}

function renderMetadata(item) {
  const panel = el("metadata-panel");
  const rows = [];
  if (item.id) rows.push(["ID", `#${item.id}`]);
  if (item.originally_available_at) rows.push(["Released", item.originally_available_at]);
  if (item.studio) rows.push(["Studio", item.studio]);
  if (item.content_rating) rows.push(["Rated", item.content_rating]);
  if (item.rating) rows.push(["Critic", Number(item.rating).toFixed(1)]);
  if (item.audience_rating) rows.push(["Audience", Number(item.audience_rating).toFixed(1)]);
  if (item.directors?.length) rows.push(["Director", item.directors.slice(0, 3).join(", ")]);
  if (item.actors?.length) rows.push(["Cast", item.actors.slice(0, 5).join(", ")]);
  if (item.artist) rows.push(["Artist", item.artist]);
  if (item.album) rows.push(["Album", item.album]);
  const labelChips = mergedChipValues(item.genres, item.tags);
  panel.innerHTML = `
    ${item.tagline ? `<p class="tagline">${escapeHtml(item.tagline)}</p>` : ""}
    ${item.summary ? `<p>${escapeHtml(item.summary)}</p>` : ""}
    ${chipList(labelChips)}
    ${chipList(item.collections)}
    <dl>${rows.map(([key, value]) => `<div><dt>${escapeHtml(key)}</dt><dd>${escapeHtml(value)}</dd></div>`).join("")}</dl>
    ${cleanupActionMenuMarkup("Fix meta", "metadata-action-menu")}
    ${metadataTagEditor(item)}
  `;
  bindCleanupActionMenu(panel, async () => {
    const result = await cleanupMediaItem(item, { refresh: false });
    if (!result) return;
    const updated = await api(`/api/media/${item.id}`);
    state.selected = { ...state.selected, ...updated };
    el("player-title").textContent = displayTitle(state.selected);
    el("bar-title").textContent = displayTitle(state.selected);
    el("subtitle-dialog-subtitle").textContent = displayTitle(state.selected);
    updateCustomPlayerBar();
    renderMetadata(state.selected);
  });
  const save = panel.querySelector('[data-action="save-tags"]');
  if (save) save.addEventListener("click", saveSelectedTags);
}

function chipList(values) {
  if (!values?.length) return "";
  return `<div class="metadata-chips">${values.slice(0, 8).map((value) => `<span>${escapeHtml(value)}</span>`).join("")}</div>`;
}

function mergedChipValues(...groups) {
  const seen = new Set();
  const values = [];
  for (const group of groups) {
    for (const value of group || []) {
      const label = String(value || "").trim();
      const key = label.toLowerCase();
      if (!label || seen.has(key)) continue;
      seen.add(key);
      values.push(label);
    }
  }
  return values;
}

function metadataTagEditor(item) {
  if (!["movie", "video", "tv"].includes(item.kind)) return "";
  const genres = (item.genres || []).length ? (item.genres || []).join(", ") : "No genres";
  return `
    <div class="tag-editor">
      <div class="tag-editor-group">
        <span>Genres</span>
        <div class="metadata-readonly-value">${escapeHtml(genres)}</div>
      </div>
      <label>
        Tags
        <input id="metadata-tags" value="${escapeHtml((item.tags || []).join(", "))}" placeholder="Slow burn, Family night" />
      </label>
      <button type="button" data-action="save-tags"><i data-lucide="tag"></i><span>Save tags</span></button>
    </div>
  `;
}

function parseTagInput(value) {
  const seen = new Set();
  const tags = [];
  for (const raw of String(value || "").split(",")) {
    const tag = raw.trim().replace(/\s+/g, " ");
    if (!tag || seen.has(tag.toLowerCase())) continue;
    seen.add(tag.toLowerCase());
    tags.push(tag);
  }
  return tags;
}

async function saveSelectedTags() {
  if (!state.selected) return;
  const button = el("metadata-panel").querySelector('[data-action="save-tags"]');
  button.disabled = true;
  try {
    const updated = await api(`/api/media/${state.selected.id}/tags`, {
      method: "PATCH",
      body: JSON.stringify({
        genres: state.selected.genres || [],
        tags: parseTagInput(el("metadata-tags").value),
      }),
    });
    state.selected = updated;
    renderMetadata(updated);
    if (state.view === "library" || state.view === "dashboard" || state.view === "catalog") {
      await loadCurrentView();
    }
  } catch (error) {
    el("subtitle-search-state").textContent = error.message;
    button.disabled = false;
  }
  icons();
}

function startDirectPlayback() {
  if (!state.selected) return;
  destroyHls();
  state.playbackMode = "direct";
  const src = `/api/media/${state.selected.id}/stream`;
  if (state.selected.kind === "music") {
    const audio = el("audio-player");
    audio.src = src;
    audio.volume = Number(el("bar-volume").value || 1);
    bindPlaybackProgress(audio);
    updateCustomPlayerBar();
    audio.play().catch(() => {});
    return;
  }
  const video = el("video-player");
  video.src = src;
  video.volume = Number(el("bar-volume").value || 1);
  attachTracks(video);
  bindPlaybackProgress(video);
  updateCustomPlayerBar();
  video.play().catch(() => {});
}

async function startHlsPlayback(options = {}) {
  if (!state.selected || state.selected.kind === "music") return;
  const current = currentPlayerElement();
  const audioTrackIndex = Number(options.audioTrackIndex ?? selectedAudioTrackIndex() ?? 0);
  const position = Number.isFinite(options.positionSeconds)
    ? Number(options.positionSeconds)
    : current && Number.isFinite(current.currentTime)
      ? Number(current.currentTime || 0)
      : Number(state.selectedProgress?.position_seconds || 0);
  const shouldAutoplay = options.autoplay !== false;
  const result = await api(`/api/media/${state.selected.id}/hls/start?audio_track=${audioTrackIndex}`, { method: "POST" });
  const manifest = `/api/media/${state.selected.id}/hls/${result.manifest || hlsManifestFilename(audioTrackIndex)}`;
  const video = el("video-player");
  destroyHls();
  state.playbackMode = "hls";
  state.selectedAudioTrackIndex = audioTrackIndex;
  state.selectedProgress = { ...(state.selectedProgress || {}), position_seconds: position, completed: false };
  if (video.canPlayType("application/vnd.apple.mpegurl")) {
    video.src = manifest;
  } else if (window.Hls && window.Hls.isSupported()) {
    state.hls = new window.Hls({ xhrSetup: (xhr) => { xhr.withCredentials = true; } });
    state.hls.loadSource(manifest);
    state.hls.attachMedia(video);
  } else {
    video.src = `/api/media/${state.selected.id}/stream`;
  }
  attachTracks(video);
  bindPlaybackProgress(video);
  updateCustomPlayerBar();
  renderAudioTrackSelector(state.selected);
  if (shouldAutoplay) video.play().catch(() => {});
}

function hlsManifestFilename(audioTrackIndex) {
  const index = Math.max(0, Number(audioTrackIndex || 0));
  return index > 0 ? `audio-${index}/index.m3u8` : "index.m3u8";
}

function bindPlaybackProgress(player) {
  player.onloadedmetadata = () => {
    if (player === el("video-player")) {
      const applied = applyNativeAudioTrack(player);
      if (!applied && state.playbackMode === "direct" && selectedAudioTrackIndex() > 0) {
        const position = Number(player.currentTime || state.selectedProgress?.position_seconds || 0);
        const shouldAutoplay = !player.paused;
        startHlsPlayback({ audioTrackIndex: selectedAudioTrackIndex(), positionSeconds: position, autoplay: shouldAutoplay }).catch(() => {});
        return;
      }
    }
    const position = Number(state.selectedProgress?.position_seconds || 0);
    const duration = Number(player.duration || state.selectedProgress?.duration_seconds || 0);
    if (!state.startFreshPlayback && !state.selectedProgress?.completed && position > 20 && (!duration || position < duration - 20)) {
      player.currentTime = position;
    }
    state.startFreshPlayback = false;
    savePlaybackProgress("start", player);
    updateCustomPlayerBar();
  };
  player.onplay = updateCustomPlayerBar;
  player.ontimeupdate = () => {
    updateCustomPlayerBar();
    if (Date.now() - state.lastProgressSentAt > 10000) savePlaybackProgress("progress", player);
  };
  player.onpause = () => {
    updateCustomPlayerBar();
    if (!state.closingPlayer) savePlaybackProgress("pause", player);
  };
  player.ondurationchange = updateCustomPlayerBar;
  player.onvolumechange = updateCustomPlayerBar;
  player.onended = () => {
    updateCustomPlayerBar();
    handlePlaybackEnded(player);
  };
}

function savePlaybackProgress(eventName, player) {
  if (!state.selected || !player || Number.isNaN(player.currentTime)) return;
  if (eventName === "start" && state.playbackStarted) return;
  if (eventName === "start") state.playbackStarted = true;
  state.lastProgressSentAt = Date.now();
  const body = playbackProgressBody(eventName, player);
  return api(`/api/media/${state.selected.id}/progress`, {
    method: "PUT",
    body: JSON.stringify(body),
  }).then(() => {
    if (eventName === "stop" || eventName === "ended" || body.completed) {
      state.currentPlayback = null;
    } else {
      state.currentPlayback = {
        ...state.selected,
        progress_seconds: body.position_seconds,
        progress_duration_seconds: body.duration_seconds,
        playback_status: eventName === "pause" ? "paused" : "active",
      };
    }
    renderResumeSurfaces(state.currentPlayback);
  }).catch(() => {});
}

function playbackProgressBody(eventName, player) {
  return {
    position_seconds: Math.max(0, player.currentTime || 0),
    duration_seconds: Number.isFinite(player.duration) ? player.duration : state.selected.duration_seconds,
    event: eventName,
    completed: eventName === "ended",
  };
}

function sendPlaybackBeacon(eventName) {
  if (!state.selected || state.closingPlayer) return;
  const player = currentPlayerElement();
  if (!player || Number.isNaN(player.currentTime)) return;
  const body = playbackProgressBody(eventName, player);
  const blob = new Blob([JSON.stringify(body)], { type: "application/json" });
  navigator.sendBeacon(`/api/media/${state.selected.id}/progress`, blob);
}

function currentPlayerElement() {
  if (!state.selected) return null;
  return state.selected.kind === "music" ? el("audio-player") : el("video-player");
}

function restorePlayerElements() {
  const stage = el("player-stage");
  const video = el("video-player");
  const audioStage = el("audio-stage");
  const audio = el("audio-player");
  if (audioStage.parentElement !== stage) stage.appendChild(audioStage);
  if (video.parentElement !== stage) stage.insertBefore(video, audioStage);
  if (audio.parentElement !== stage) stage.appendChild(audio);
  el("mini-player").classList.add("hidden");
  state.playerMinimized = false;
}

function showPlayerDialog() {
  if (!el("player-dialog").open) el("player-dialog").showModal();
  updateOverlayScrollLock();
}

function minimizePlayer() {
  if (!state.playerOpen || state.playerMinimized || !state.selected) return;
  const player = currentPlayerElement();
  if (!player) return;
  state.playerStageHover = false;
  clearPlayerStageClickTimer();
  const stage = el("mini-player-stage");
  stage.innerHTML = "";
  stage.appendChild(player);
  el("mini-player-title").textContent = displayTitle(state.selected);
  el("mini-player-meta").textContent = metaLine(state.selected);
  el("mini-player").classList.remove("hidden");
  el("mini-player").classList.toggle("mini-player-audio", state.selected.kind === "music");
  state.playerMinimized = true;
  if (el("player-dialog").open) el("player-dialog").close();
  updateCustomPlayerBar();
  icons();
}

function restorePlayerFromMini() {
  if (!state.playerOpen || !state.playerMinimized) return;
  restorePlayerElements();
  showPlayerDialog();
  updateCustomPlayerBar();
  icons();
}

function updateMiniPlayer() {
  const mini = el("mini-player");
  const button = el("mini-player-play");
  if (!mini || !button || mini.classList.contains("hidden")) return;
  const player = currentPlayerElement();
  const icon = player && !player.paused ? "pause" : "play";
  button.innerHTML = `<i data-lucide="${icon}"></i>`;
  if (state.selected) {
    const duration = player && Number.isFinite(player.duration) ? player.duration : Number(state.selected.duration_seconds || 0);
    const position = player ? Number(player.currentTime || 0) : 0;
    const progress = duration ? `${formatDuration(position)} / ${formatDuration(duration)}` : metaLine(state.selected);
    el("mini-player-meta").textContent = progress;
  }
}

function renderAudioStage(item) {
  const stage = el("audio-stage");
  const isMusic = item.kind === "music";
  stage.classList.toggle("hidden", !isMusic);
  if (!isMusic) {
    stage.innerHTML = "";
    return;
  }
  stage.innerHTML = `
    <div class="audio-stage-art">${posterImageMarkup(item.id, "disc-3")}</div>
    <div class="audio-stage-copy">
      <span>${escapeHtml(item.artist || "Now playing")}</span>
      <strong>${escapeHtml(item.title || "Track")}</strong>
      <small>${escapeHtml([item.album, item.year].filter(Boolean).join(" · "))}</small>
    </div>
  `;
}

function mediaAudioTracks(item = state.selected) {
  return Array.isArray(item?.audio_tracks) ? item.audio_tracks : [];
}

function defaultAudioTrackIndex(item) {
  const tracks = mediaAudioTracks(item);
  const englishTrackPosition = tracks.findIndex(isEnglishAudioTrack);
  if (englishTrackPosition >= 0) {
    const englishIndex = Number(tracks[englishTrackPosition]?.index ?? englishTrackPosition);
    if (Number.isInteger(englishIndex) && englishIndex >= 0) return englishIndex;
  }
  const defaultTrack = tracks.find((track) => track?.default);
  const index = Number(defaultTrack?.index);
  return Number.isInteger(index) && index >= 0 ? index : 0;
}

function isEnglishAudioTrack(track) {
  const candidates = [track?.language, track?.title, track?.label]
    .map((value) => String(value || "").trim().toLowerCase())
    .filter(Boolean);
  return candidates.some((value) => value === "en" || value === "eng" || /\benglish\b/.test(value));
}

function audioTrackLabel(track, index) {
  return track?.label || [
    track?.title,
    track?.language && String(track.language).toLowerCase() !== "und" ? String(track.language).toUpperCase() : "",
    track?.codec ? String(track.codec).toUpperCase() : "",
    track?.channels ? `${track.channels}ch` : "",
  ].filter(Boolean).join(" · ") || `Audio ${index + 1}`;
}

function renderAudioTrackSelector(item = state.selected) {
  const control = el("audio-track-control");
  const select = el("audio-track-select");
  const tracks = mediaAudioTracks(item);
  const visible = item?.kind !== "music" && tracks.length > 1;
  control.classList.toggle("hidden", !visible);
  select.innerHTML = "";
  if (!visible) return;
  for (const [index, track] of tracks.entries()) {
    const option = document.createElement("option");
    option.value = String(Number(track.index ?? index));
    option.textContent = audioTrackLabel(track, index);
    option.selected = Number(option.value) === Number(state.selectedAudioTrackIndex || 0);
    select.appendChild(option);
  }
}

function selectedAudioTrackIndex() {
  const tracks = mediaAudioTracks();
  const wanted = Number(state.selectedAudioTrackIndex || 0);
  if (!tracks.length) return 0;
  return tracks.some((track, index) => Number(track?.index ?? index) === wanted) ? wanted : 0;
}

function applyNativeAudioTrack(player = el("video-player")) {
  const tracks = player?.audioTracks;
  if (!tracks || typeof tracks.length !== "number" || tracks.length < 2) return false;
  const selected = selectedAudioTrackIndex();
  for (let index = 0; index < tracks.length; index += 1) {
    tracks[index].enabled = index === selected;
  }
  return true;
}

async function handleAudioTrackChange(event) {
  if (!state.selected || state.selected.kind === "music") return;
  state.selectedAudioTrackIndex = Number(event.target.value || 0);
  renderAudioTrackSelector(state.selected);
  const player = currentPlayerElement();
  const position = player && Number.isFinite(player.currentTime) ? player.currentTime : Number(state.selectedProgress?.position_seconds || 0);
  const shouldAutoplay = player ? !player.paused : true;
  if (applyNativeAudioTrack(player)) return;
  await startHlsPlayback({ audioTrackIndex: state.selectedAudioTrackIndex, positionSeconds: position, autoplay: shouldAutoplay });
}

function updateCustomPlayerBar() {
  const player = currentPlayerElement();
  const play = el("bar-play");
  const seek = el("bar-seek");
  const current = el("bar-current");
  const duration = el("bar-duration");
  const volume = el("bar-volume");
  const hasPlayer = Boolean(player);
  play.disabled = !hasPlayer;
  seek.disabled = !hasPlayer;
  el("bar-back").disabled = !hasPlayer;
  el("bar-forward").disabled = !hasPlayer;
  el("bar-stop").disabled = !hasPlayer;
  el("bar-fullscreen").classList.toggle("hidden", state.selected?.kind === "music");
  updatePlaybackQueueControls();
  if (!player) {
    current.textContent = "0:00";
    duration.textContent = "0:00";
    seek.value = "0";
    play.innerHTML = '<i data-lucide="play"></i>';
    icons();
    return;
  }
  const total = Number.isFinite(player.duration) ? player.duration : Number(state.selected?.duration_seconds || 0);
  const position = Number(player.currentTime || 0);
  current.textContent = formatDuration(position);
  duration.textContent = total ? formatDuration(total) : "0:00";
  if (!state.seekingPlayback) {
    seek.value = total ? String(Math.max(0, Math.min(1000, Math.round((position / total) * 1000)))) : "0";
  }
  volume.value = String(player.volume);
  play.innerHTML = `<i data-lucide="${player.paused ? "play" : "pause"}"></i>`;
  updateFullscreenButton();
  updateMiniPlayer();
  icons();
}

function toggleCurrentPlayback() {
  const player = currentPlayerElement();
  if (!player) return;
  if (player.paused) player.play().catch(() => {});
  else player.pause();
  updateCustomPlayerBar();
}

function seekRelative(deltaSeconds) {
  const player = currentPlayerElement();
  if (!player) return;
  const duration = Number.isFinite(player.duration) ? player.duration : Number(state.selected?.duration_seconds || 0);
  const next = Math.max(0, Math.min(duration || Number.MAX_SAFE_INTEGER, Number(player.currentTime || 0) + deltaSeconds));
  player.currentTime = next;
  updateCustomPlayerBar();
  savePlaybackProgress("progress", player);
}

function handleSeekInput(event) {
  const player = currentPlayerElement();
  if (!player) return;
  const duration = Number.isFinite(player.duration) ? player.duration : Number(state.selected?.duration_seconds || 0);
  if (!duration) return;
  state.seekingPlayback = true;
  player.currentTime = (Number(event.target.value || 0) / 1000) * duration;
  state.seekingPlayback = false;
  updateCustomPlayerBar();
  savePlaybackProgress("progress", player);
}

function setPlayerVolume(value) {
  const volume = Math.max(0, Math.min(1, Number.isFinite(value) ? value : 1));
  [el("video-player"), el("audio-player")].forEach((player) => {
    player.volume = volume;
  });
  updateCustomPlayerBar();
}

function isEditableTextTarget(target) {
  if (!(target instanceof Element)) return false;
  if (target.closest("textarea, select, [contenteditable='true']")) return true;
  const input = target.closest("input");
  if (!input) return false;
  const type = (input.getAttribute("type") || "text").toLowerCase();
  return !["button", "checkbox", "file", "radio", "range", "reset", "submit"].includes(type);
}

function shouldIgnorePlaybackShortcut(event) {
  if (!state.playerOpen || event.metaKey || event.ctrlKey || event.altKey) return true;
  if (isSubtitleDialogOpen()) return true;
  if (!isPlaybackShortcutActive()) return true;
  return isEditableTextTarget(event.target);
}

function isPlaybackShortcutActive() {
  return !state.playerMinimized && state.selected?.kind !== "music" && (isPlayerFullscreen() || state.playerStageHover);
}

function isPlaybackShortcutKey(event) {
  return event.code === "Space" || ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key);
}

function claimPlaybackShortcut(event) {
  event.preventDefault();
  event.stopImmediatePropagation();
}

function handlePlaybackKeyboard(event) {
  if (shouldIgnorePlaybackShortcut(event) || !isPlaybackShortcutKey(event)) return;
  claimPlaybackShortcut(event);
  handleFullscreenActivity(event);
  if (event.code === "Space") {
    toggleCurrentPlayback();
    return;
  }
  if (event.key === "ArrowLeft") {
    seekRelative(-10);
    return;
  }
  if (event.key === "ArrowRight") {
    seekRelative(30);
    return;
  }
  if (event.key === "ArrowUp") {
    adjustPlayerVolume(0.05);
    return;
  }
  if (event.key === "ArrowDown") {
    adjustPlayerVolume(-0.05);
  }
}

function suppressPlaybackKeyboardDefault(event) {
  if (shouldIgnorePlaybackShortcut(event) || !isPlaybackShortcutKey(event)) return;
  claimPlaybackShortcut(event);
}

function handlePlaybackWheel(event) {
  if (!state.playerOpen || event.metaKey || event.ctrlKey || event.altKey || isEditableTextTarget(event.target)) return;
  if (!isPlaybackShortcutActive()) return;
  event.preventDefault();
  adjustPlayerVolume(event.deltaY < 0 ? 0.04 : -0.04);
}

function clearPlayerStageClickTimer() {
  if (!state.playerStageClickTimer) return;
  window.clearTimeout(state.playerStageClickTimer);
  state.playerStageClickTimer = null;
}

function handlePlayerStageClick(event) {
  if (state.selected?.kind === "music" || !(event.target instanceof Element)) return;
  if (event.target.closest("button, input, select, textarea, a")) return;
  if (event.detail !== 1) return;
  clearPlayerStageClickTimer();
  state.playerStageClickTimer = window.setTimeout(() => {
    state.playerStageClickTimer = null;
    toggleCurrentPlayback();
  }, 220);
}

function handlePlayerStageDoubleClick(event) {
  if (state.selected?.kind === "music") return;
  event.preventDefault();
  clearPlayerStageClickTimer();
  togglePlayerFullscreen();
}

function adjustPlayerVolume(delta) {
  const player = currentPlayerElement();
  const current = player ? Number(player.volume) : Number(el("bar-volume").value || 1);
  setPlayerVolume(current + delta);
}

function playerFullscreenTarget() {
  return document.querySelector("#player-dialog .player-main");
}

function isPlayerFullscreen() {
  const target = playerFullscreenTarget();
  const fullscreenElement = document.fullscreenElement || document.webkitFullscreenElement;
  return Boolean(target && fullscreenElement && (fullscreenElement === target || target.contains(fullscreenElement)));
}

function clearFullscreenControlsTimer() {
  if (!state.fullscreenControlsTimer) return;
  window.clearTimeout(state.fullscreenControlsTimer);
  state.fullscreenControlsTimer = null;
}

function showFullscreenControls() {
  const target = playerFullscreenTarget();
  if (!target) return;
  target.classList.remove("fullscreen-controls-hidden");
  clearFullscreenControlsTimer();
  if (!isPlayerFullscreen()) return;
  state.fullscreenControlsTimer = window.setTimeout(hideFullscreenControls, 5000);
}

function hideFullscreenControls() {
  const target = playerFullscreenTarget();
  if (!target || !isPlayerFullscreen()) return;
  target.classList.add("fullscreen-controls-hidden");
}

function handleFullscreenActivity() {
  if (isPlayerFullscreen()) showFullscreenControls();
}

function handleFullscreenChange() {
  const target = playerFullscreenTarget();
  clearFullscreenControlsTimer();
  if (target) target.classList.remove("fullscreen-controls-hidden");
  updateFullscreenButton();
  if (isPlayerFullscreen()) showFullscreenControls();
}

async function togglePlayerFullscreen() {
  if (state.selected?.kind === "music") return;
  if (state.playerMinimized) restorePlayerFromMini();
  const fullscreenElement = document.fullscreenElement || document.webkitFullscreenElement;
  try {
    if (fullscreenElement) {
      const exit = document.exitFullscreen || document.webkitExitFullscreen;
      if (exit) await exit.call(document);
      updateFullscreenButton();
      return;
    }
    const target = document.querySelector("#player-dialog .player-main") || el("player-stage") || el("video-player");
    const request = target?.requestFullscreen || target?.webkitRequestFullscreen;
    if (request) {
      await request.call(target);
    } else if (el("video-player").webkitEnterFullscreen) {
      el("video-player").webkitEnterFullscreen();
    } else {
      throw new Error("Fullscreen is not available in this browser.");
    }
  } catch (error) {
    showToast("Fullscreen failed", error.message, 8000);
  } finally {
    handleFullscreenChange();
  }
}

function updateFullscreenButton() {
  const button = el("bar-fullscreen");
  if (!button) return;
  const active = Boolean(document.fullscreenElement || document.webkitFullscreenElement);
  button.innerHTML = `<i data-lucide="${active ? "minimize" : "maximize"}"></i>`;
  button.title = active ? "Exit fullscreen" : "Fullscreen";
  button.setAttribute("aria-label", button.title);
  icons();
}

function toggleSubtitleTools(visible) {
  const sidebar = el("subtitle-sidebar");
  if (sidebar) sidebar.classList.toggle("hidden", !visible);
  if (!visible) closeSubtitleDialog();
}

function isSubtitleDialogOpen() {
  const dialog = el("subtitle-dialog");
  return Boolean(dialog && !dialog.classList.contains("hidden"));
}

function closeSubtitleDialog() {
  el("subtitle-dialog")?.classList.add("hidden");
}

function openSubtitleDialog() {
  if (state.selected?.kind === "music") return;
  el("subtitle-dialog-subtitle").textContent = state.selected ? displayTitle(state.selected) : el("player-title").textContent;
  updateSubtitleSidebar();
  el("subtitle-dialog").classList.remove("hidden");
  el("subtitle-dialog").querySelector(".subtitle-dialog-shell")?.scrollTo({ top: 0 });
  el("subtitle-dialog").querySelector(".subtitle-dialog-layout")?.scrollTo({ top: 0 });
  updateOverlayScrollLock();
  el("close-subtitle-dialog").focus({ preventScroll: true });
  icons();
}

function resetMusicQueueSearch() {
  state.musicQueueSearchQuery = "";
  state.musicQueueSearchResults = [];
  state.musicQueueSearchStatus = "";
  state.musicQueueSearchToken += 1;
}

function musicQueueTrackMeta(track) {
  return [track.artist, track.album, track.year].filter(Boolean).join(" · ");
}

function musicQueueSearchMarkup() {
  return `
    <div class="queue-search">
      <label class="search queue-search-input">
        <i data-lucide="search"></i>
        <input id="music-queue-search" value="${escapeHtml(state.musicQueueSearchQuery)}" placeholder="Add track to queue" autocomplete="off" />
      </label>
      <div id="music-queue-search-results" class="queue-search-results"></div>
    </div>
  `;
}

function renderMusicQueueSearchResults() {
  const container = el("music-queue-search-results");
  if (!container) return;
  const query = state.musicQueueSearchQuery.trim();
  if (!query) {
    container.innerHTML = "";
    return;
  }
  if (query.length < 2) {
    container.innerHTML = '<div class="queue-search-state">Type at least 2 characters.</div>';
    return;
  }
  if (state.musicQueueSearchStatus === "loading") {
    container.innerHTML = '<div class="queue-search-state"><i data-lucide="loader-2"></i><span>Searching music...</span></div>';
    icons();
    return;
  }
  if (state.musicQueueSearchStatus === "error") {
    container.innerHTML = '<div class="queue-search-state error-state">Search failed.</div>';
    return;
  }
  if (!state.musicQueueSearchResults.length) {
    container.innerHTML = '<div class="queue-search-state">No matching tracks.</div>';
    return;
  }
  const queuedIds = new Set(state.musicQueue.items.map((track) => track.id));
  const results = state.musicQueueSearchResults.slice(0, 5);
  container.innerHTML = results.map((track) => {
    const queued = queuedIds.has(track.id);
    return `
      <div class="queue-search-result ${queued ? "queued" : ""}" data-id="${track.id}">
        <button type="button" class="queue-search-main" data-action="queue" ${queued ? "disabled" : ""}>
          <span class="queue-search-copy">
            <strong>${escapeHtml(displayTitle(track))}</strong>
            <small>${escapeHtml(musicQueueTrackMeta(track))}</small>
          </span>
        </button>
        <span class="queue-search-actions">
          <button type="button" class="queue-search-action" data-action="list" title="Manage lists" aria-label="Manage lists for ${escapeHtml(displayTitle(track))}">
            <i data-lucide="list-plus"></i>
          </button>
          <button type="button" class="queue-search-action ${queued ? "queued" : ""}" data-action="queue" ${queued ? "disabled" : ""} title="${queued ? "Already in queue" : "Add to queue"}" aria-label="${queued ? "Already in queue" : `Add ${escapeHtml(displayTitle(track))} to queue`}">
            <i data-lucide="${queued ? "check" : "plus"}"></i>
          </button>
        </span>
      </div>
    `;
  }).join("");
  container.querySelectorAll('[data-action="queue"]').forEach((button) => {
    button.addEventListener("click", () => {
      const track = results.find((item) => String(item.id) === button.closest(".queue-search-result")?.dataset.id);
      if (track) appendTrackToMusicQueue(track);
    });
  });
  container.querySelectorAll('[data-action="list"]').forEach((button) => {
    button.addEventListener("click", () => {
      const track = results.find((item) => String(item.id) === button.closest(".queue-search-result")?.dataset.id);
      if (track) openListDialog(mediaListPayload(track));
    });
  });
  icons();
}

function handleMusicQueueSearchInput(event) {
  state.musicQueueSearchQuery = event.target.value;
  state.musicQueueSearchResults = [];
  state.musicQueueSearchToken += 1;
  const query = state.musicQueueSearchQuery.trim();
  if (!query || query.length < 2) {
    state.musicQueueSearchStatus = query ? "short" : "";
    renderMusicQueueSearchResults();
    return;
  }
  state.musicQueueSearchStatus = "loading";
  renderMusicQueueSearchResults();
  debouncedMusicQueueSearch(state.musicQueueSearchToken);
}

async function searchMusicQueueTracks(token) {
  const query = state.musicQueueSearchQuery.trim();
  if (query.length < 2) return;
  try {
    const params = new URLSearchParams({ kind: "music", q: query, limit: "5" });
    const data = await api(`/api/media?${params}`);
    if (token !== state.musicQueueSearchToken) return;
    state.musicQueueSearchResults = musicTracks(data.items || []).slice(0, 5);
    state.musicQueueSearchStatus = "ready";
  } catch (_) {
    if (token !== state.musicQueueSearchToken) return;
    state.musicQueueSearchResults = [];
    state.musicQueueSearchStatus = "error";
  }
  renderMusicQueueSearchResults();
}

function appendTrackToMusicQueue(track) {
  if (!track?.id || track.kind !== "music") return;
  if (state.musicQueue.items.some((item) => item.id === track.id)) {
    showToast("Already in queue", displayTitle(track));
    renderMusicQueueSearchResults();
    return;
  }
  if (!state.musicQueue.items.length && state.selected?.kind === "music") {
    state.musicQueue.items = [state.selected];
    state.musicQueue.originalItems = [state.selected];
    state.musicQueue.index = 0;
    state.musicQueue.source = state.selected.album || state.selected.artist || "Music";
  }
  state.musicQueue.items.push(track);
  if (!state.musicQueue.originalItems.some((item) => item.id === track.id)) {
    state.musicQueue.originalItems.push(track);
  }
  if (state.musicQueue.index < 0) state.musicQueue.index = 0;
  if (!state.musicQueue.source) state.musicQueue.source = "Queue";
  resetMusicQueueSearch();
  renderMusicPlayerControls();
  showToast("Added to queue", displayTitle(track));
}

function renderMusicPlayerControls() {
  const isMusic = state.selected?.kind === "music";
  const controls = el("music-player-controls");
  const panel = el("music-queue-panel");
  const detailsPanel = panel.closest(".details-panel");
  const playerDialog = el("player-dialog");
  controls.classList.toggle("hidden", !isMusic);
  panel.classList.toggle("hidden", !isMusic);
  if (detailsPanel) detailsPanel.classList.toggle("music-sidebar-active", isMusic);
  if (playerDialog) playerDialog.classList.toggle("music-player-active", isMusic);
  if (!isMusic) {
    panel.innerHTML = "";
    updatePlaybackQueueControls();
    return;
  }
  const index = currentQueueTrackIndex();
  el("music-prev").disabled = index <= 0;
  el("music-next").disabled = index < 0 || index >= state.musicQueue.items.length - 1;
  el("music-shuffle").classList.toggle("active", state.musicQueue.shuffle);
  el("music-shuffle").setAttribute("aria-pressed", state.musicQueue.shuffle ? "true" : "false");
  const rows = state.musicQueue.items.map((track, trackIndex) => `
    <button type="button" class="queue-row ${trackIndex === index ? "active" : ""}" data-index="${trackIndex}">
      <span>${escapeHtml(String(trackIndex + 1).padStart(2, "0"))}</span>
      <strong>${escapeHtml(track.title)}</strong>
      <small>${escapeHtml(track.artist || track.album || "")}</small>
    </button>
  `).join("");
  panel.innerHTML = `
    <div class="queue-heading">
      <h4>Queue</h4>
      <small>${escapeHtml(state.musicQueue.source || pluralize(state.musicQueue.items.length, "track"))}</small>
    </div>
    ${musicQueueSearchMarkup()}
    <div class="queue-list">${rows || '<div class="muted-row">No queued tracks.</div>'}</div>
  `;
  const searchInput = el("music-queue-search");
  if (searchInput) {
    searchInput.addEventListener("input", handleMusicQueueSearchInput);
  }
  renderMusicQueueSearchResults();
  panel.querySelectorAll(".queue-row").forEach((button) => {
    button.addEventListener("click", () => {
      playMusicQueueIndex(Number(button.dataset.index || 0));
    });
  });
  updatePlaybackQueueControls();
  icons();
}

function updatePlaybackQueueControls() {
  const previous = el("bar-prev-item");
  const next = el("bar-next-item");
  if (!previous || !next) return;
  const isMusic = state.selected?.kind === "music";
  const items = isMusic ? state.musicQueue.items : state.playbackQueue.items;
  const index = currentPlaybackQueueIndex();
  const visible = Boolean(state.selected) && items.length > 1;
  previous.classList.toggle("hidden", !visible);
  next.classList.toggle("hidden", !visible);
  previous.disabled = !visible || index <= 0;
  next.disabled = !visible || index < 0 || index >= items.length - 1;
  const label = isMusic ? "track" : "title";
  previous.title = `Previous ${label}`;
  previous.setAttribute("aria-label", `Previous ${label}`);
  next.title = `Next ${label}`;
  next.setAttribute("aria-label", `Next ${label}`);
}

function destroyHls() {
  if (state.hls) {
    state.hls.destroy();
    state.hls = null;
  }
}

async function renderSubtitles() {
  if (state.selected?.kind === "music") {
    el("subtitle-list").innerHTML = "";
    el("subtitle-results").innerHTML = "";
    el("subtitle-search-state").textContent = "";
    state.selectedSubtitleId = null;
    updateSubtitleSidebar();
    return;
  }
  const data = await api(`/api/media/${state.selected.id}/subtitles`);
  state.selected.subtitles = data.items;
  const list = el("subtitle-list");
  list.innerHTML = "";
  if (!data.items.length) {
    state.selectedSubtitleId = null;
    list.innerHTML = '<div class="subtitle-row muted-row"><span>No local subtitles</span></div>';
    updateSubtitleSidebar();
    return;
  }
  if (!subtitleExists(state.selectedSubtitleId, data.items)) {
    state.selectedSubtitleId = defaultSubtitleId(data.items);
  }
  for (const subtitle of data.items) {
    const active = String(subtitle.id) === String(state.selectedSubtitleId);
    const row = document.createElement("div");
    row.className = `subtitle-row ${active ? "active" : ""}`;
    row.dataset.subtitleId = String(subtitle.id);
    const title = subtitleDisplayTitle(subtitle);
    const meta = subtitleMetaParts(subtitle);
    row.innerHTML = `
      <div>
        <strong title="${escapeHtml(title)}">${escapeHtml(title)}</strong>
        <small>
          ${meta.map((part) => `<span>${escapeHtml(part)}</span>`).join("")}
          <span class="subtitle-status">${active ? "Selected" : ""}</span>
        </small>
      </div>
      <button type="button" class="icon-button" title="${active ? "Selected subtitle" : "Use subtitle"}" aria-label="${active ? "Selected subtitle" : "Use subtitle"}">
        <i data-lucide="${active ? "check" : "captions"}"></i>
      </button>
    `;
    row.querySelector("button").addEventListener("click", () => {
      selectSubtitle(subtitle.id);
    });
    list.appendChild(row);
  }
  updateSubtitleSidebar();
  icons();
}

function currentSubtitle() {
  const subtitles = state.selected?.subtitles || [];
  return subtitles.find((subtitle) => String(subtitle.id) === String(state.selectedSubtitleId || "")) || null;
}

function subtitlePathName(subtitle) {
  const path = String(subtitle?.path || "").trim();
  return path ? path.split(/[\\/]/).pop() : "";
}

function escapeRegExp(value) {
  return String(value || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function subtitleDisplayTitle(subtitle) {
  const label = String(subtitle?.label || "").trim();
  const source = String(subtitle?.source || "").trim();
  const language = String(subtitle?.language || "").trim();
  const languagePattern = language ? escapeRegExp(language) : "[a-z]{2,3}";
  const sourcePattern = source ? escapeRegExp(source) : ".+";
  const generic = new RegExp(`^${languagePattern}\\s*-\\s*${sourcePattern}$`, "i");
  if (label && !generic.test(label) && !/^\d+$/.test(label)) return label;
  const filename = subtitlePathName(subtitle);
  if (filename) {
    const cleaned = filename
      .replace(/\.(srt|vtt|ass|ssa)$/i, "")
      .replace(/^\d+\.[a-z0-9_-]+\.[a-z0-9_-]+\./i, "")
      .replace(/[._]+/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    if (cleaned && !/^\d+$/.test(cleaned)) return cleaned;
  }
  const provider = subtitleSourceLabel(source);
  const identifier = label || subtitle?.id;
  return identifier ? `${provider} #${identifier}` : `${(language || "und").toUpperCase()} subtitle`;
}

function subtitleSourceLabel(source) {
  const value = String(source || "").trim();
  if (!value) return "Local";
  if (value.toLowerCase() === "opensubtitles") return "OpenSubtitles";
  if (value.toLowerCase() === "subdl") return "SubDL";
  return value;
}

function subtitleMetaParts(subtitle) {
  return [
    String(subtitle?.language || "und").toUpperCase(),
    subtitleSourceLabel(subtitle?.source),
    subtitle?.format ? String(subtitle.format).toUpperCase() : "",
    subtitle?.created_at ? `Saved ${formatDate(subtitle.created_at)}` : "",
  ].filter(Boolean);
}

function subtitleSummaryText() {
  if (!state.selected || state.selected.kind === "music") return "No subtitle selected";
  const subtitle = currentSubtitle();
  if (subtitle) {
    const detail = subtitleMetaParts(subtitle).slice(1).join(" · ");
    return detail ? `${subtitleDisplayTitle(subtitle)} · ${detail}` : subtitleDisplayTitle(subtitle);
  }
  return (state.selected.subtitles || []).length ? "No subtitle selected" : "No downloaded subtitles";
}

function updateSubtitleSidebar() {
  const text = subtitleSummaryText();
  const sidebarCurrent = el("subtitle-current");
  const dialogCurrent = el("subtitle-current-dialog");
  if (sidebarCurrent) sidebarCurrent.textContent = text;
  if (dialogCurrent) dialogCurrent.textContent = text;
}

function subtitleExists(subtitleId, subtitles) {
  if (!subtitleId) return false;
  return subtitles.some((subtitle) => String(subtitle.id) === String(subtitleId));
}

function subtitleCanAttach(subtitle) {
  return ["srt", "vtt"].includes(String(subtitle?.format || "").toLowerCase());
}

function defaultSubtitleId(subtitles) {
  return subtitles.find(subtitleCanAttach)?.id || null;
}

function updateSubtitleSelectionUi() {
  const rows = [...el("subtitle-list").querySelectorAll(".subtitle-row[data-subtitle-id]")];
  for (const row of rows) {
    const active = row.dataset.subtitleId === String(state.selectedSubtitleId || "");
    row.classList.toggle("active", active);
    const status = row.querySelector(".subtitle-status");
    if (status) status.textContent = active ? "Selected" : "";
    const button = row.querySelector("button");
    if (button) {
      button.title = active ? "Selected subtitle" : "Use subtitle";
      button.setAttribute("aria-label", button.title);
      button.innerHTML = `<i data-lucide="${active ? "check" : "captions"}"></i>`;
    }
  }
  updateSubtitleSidebar();
  icons();
}

function syncSubtitleTrackModes(video = el("video-player")) {
  const selectedId = String(state.selectedSubtitleId || "");
  [...video.querySelectorAll("track")].forEach((trackEl) => {
    const active = selectedId && trackEl.dataset.subtitleId === selectedId;
    trackEl.default = active;
    if (trackEl.track) trackEl.track.mode = active ? "showing" : "disabled";
  });
}

function attachTracks(video) {
  [...video.querySelectorAll("track")].forEach((track) => track.remove());
  const subtitles = state.selected.subtitles || [];
  if (!subtitleExists(state.selectedSubtitleId, subtitles)) {
    state.selectedSubtitleId = defaultSubtitleId(subtitles);
  }
  subtitles.forEach((subtitle) => {
    if (!subtitleCanAttach(subtitle)) return;
    const track = document.createElement("track");
    track.kind = "subtitles";
    track.label = subtitleDisplayTitle(subtitle);
    track.srclang = subtitle.language;
    track.src = `/api/media/${state.selected.id}/subtitles/${subtitle.id}/content`;
    track.dataset.subtitleId = String(subtitle.id);
    track.default = String(subtitle.id) === String(state.selectedSubtitleId);
    track.addEventListener("load", () => syncSubtitleTrackModes(video));
    video.appendChild(track);
  });
  window.requestAnimationFrame(() => syncSubtitleTrackModes(video));
  updateSubtitleSelectionUi();
}

function selectSubtitle(subtitleId) {
  const video = el("video-player");
  state.selectedSubtitleId = subtitleId;
  syncSubtitleTrackModes(video);
  updateSubtitleSelectionUi();
  updateSubtitleSidebar();
}

async function searchSubtitles(event) {
  event.preventDefault();
  if (!state.selected) return;
  const languages = encodeURIComponent(el("subtitle-languages").value || "en");
  const container = el("subtitle-results");
  const searchState = el("subtitle-search-state");
  searchState.textContent = "Searching subtitle providers...";
  container.innerHTML = "";
  let results;
  try {
    results = await api(`/api/media/${state.selected.id}/subtitles/search?languages=${languages}`);
  } catch (error) {
    searchState.textContent = error.message;
    return;
  }
  searchState.textContent = "";
  container.innerHTML = "";
  if (results.providers?.length) {
    const configured = results.providers.filter((provider) => provider.configured).map((provider) => provider.label);
    el("subtitle-provider-status").textContent = configured.length ? configured.join(", ") : "No providers";
    if (!configured.length) {
      searchState.textContent = "No subtitle providers configured. Add an OpenSubtitles or SubDL API key, then restart the service.";
    }
  }
  for (const error of results.errors || []) {
    const row = document.createElement("div");
    row.className = "subtitle-result error-row";
    row.innerHTML = `<span>${escapeHtml(error.provider)}: ${escapeHtml(error.detail)}</span>`;
    container.appendChild(row);
  }
  if (!results.items.length) {
    const row = document.createElement("div");
    row.className = "subtitle-result muted-row";
    row.innerHTML = "<span>No matches found</span>";
    container.appendChild(row);
    revealSubtitleResults(container);
    return;
  }
  for (const result of results.items) {
    const row = document.createElement("div");
    row.className = `subtitle-result ${result.best_match ? "best-match" : ""}`;
    const release = result.release || "Untitled subtitle";
    const downloads = formatSubtitleDownloads(result.downloads);
    const trusted = result.from_trusted ? "trusted" : result.from_trusted === false ? "unverified" : "";
    const rating = result.ratings ? `rating ${result.ratings}` : "";
    const matchReasons = Array.isArray(result.match_reasons) ? result.match_reasons.slice(0, 3) : [];
    const meta = [
      result.best_match ? "Best match" : "",
      result.provider_label || result.provider || "Provider",
      result.language || "und",
      downloads,
      rating,
      trusted,
      result.match_score ? `score ${result.match_score}` : "",
    ].filter(Boolean);
    row.innerHTML = `
      <div class="subtitle-result-copy">
        <div class="subtitle-result-meta">
          ${meta.map((part) => `<span class="${part === "Best match" ? "subtitle-best-match" : part.endsWith(" dl") ? "subtitle-download-count" : ""}">${escapeHtml(part)}</span>`).join("")}
        </div>
        <small class="subtitle-result-title" title="${escapeHtml(release)}">${escapeHtml(release)}</small>
        ${matchReasons.length ? `<small class="subtitle-match-reasons">${matchReasons.map(escapeHtml).join(" · ")}</small>` : ""}
      </div>
      <button type="button" class="icon-button subtitle-download-button" title="Save subtitle" aria-label="Save subtitle">
        <i data-lucide="download"></i>
      </button>
    `;
    const button = row.querySelector("button");
    button.addEventListener("click", async () => {
      button.disabled = true;
      button.innerHTML = '<i data-lucide="loader-circle"></i>';
      icons();
      try {
        const saved = await api(`/api/media/${state.selected.id}/subtitles/download`, {
          method: "POST",
          body: JSON.stringify(result),
        });
        const subtitleId = saved.subtitle?.id || null;
        if (subtitleId) state.selectedSubtitleId = subtitleId;
        button.innerHTML = '<i data-lucide="check"></i>';
        button.title = "Saved";
        button.setAttribute("aria-label", "Subtitle saved");
        await renderSubtitles();
        attachTracks(el("video-player"));
        if (subtitleId) selectSubtitle(subtitleId);
      } catch (error) {
        button.disabled = false;
        button.innerHTML = '<i data-lucide="download"></i>';
        button.title = "Retry subtitle download";
        button.setAttribute("aria-label", "Retry subtitle download");
        searchState.textContent = error.message;
      }
      icons();
    });
    container.appendChild(row);
  }
  revealSubtitleResults(container);
  icons();
}

function revealSubtitleResults(container) {
  if (!container?.children.length) return;
  requestAnimationFrame(() => {
    const scrollers = [
      container.closest(".details-panel"),
      container.closest(".subtitle-dialog-shell"),
      container.closest(".subtitle-dialog-layout"),
      container.closest("dialog"),
    ].filter(Boolean);
    for (const scroller of scrollers) {
      revealWithinScroller(scroller, container);
    }
  });
}

function revealWithinScroller(scroller, target) {
  if (!scroller || scroller.scrollHeight <= scroller.clientHeight) return;
  const padding = 12;
  const scrollerRect = scroller.getBoundingClientRect();
  const targetRect = target.getBoundingClientRect();
  if (targetRect.top >= scrollerRect.top + padding && targetRect.bottom <= scrollerRect.bottom - padding) return;
  const nextTop = Math.max(0, scroller.scrollTop + targetRect.top - scrollerRect.top - padding);
  scroller.scrollTo({ top: nextTop, behavior: "smooth" });
}

async function runLibraryJob(path, label) {
  if (state.libraryScanJobId) {
    showToast("Scan already running", "Wait for the current library scan to finish.", 5200);
    return;
  }
  const scanButton = el("scan");
  const progressToast = showToast("Scanning libraries", "Queued scan", 0);
  progressToast?.setProgress(null);
  const restoreScanButton = () => {
    if (!scanButton) return;
    scanButton.disabled = false;
    scanButton.classList.remove("is-loading");
    scanButton.innerHTML = '<i data-lucide="scan-line"></i>';
    icons();
  };
  if (scanButton) {
    scanButton.disabled = true;
    scanButton.classList.add("is-loading");
    scanButton.innerHTML = '<i data-lucide="loader-circle"></i>';
    icons();
  }
  try {
    const started = await api(`${path}?background=true`, { method: "POST" });
    state.libraryScanJobId = started.job_id || null;
    const result = started.job_id ? await pollLibraryJob(started.job_id, progressToast) : started;
    const summary = libraryJobSummary(result);
    progressToast?.setProgress(100);
    progressToast?.update(label, summary);
    window.setTimeout(() => progressToast?.remove(), 8000);
    await loadSidebarCounts();
    await loadCurrentView();
  } catch (error) {
    const activeJobId = error.status === 409 && error.detail && typeof error.detail === "object" ? error.detail.job_id : null;
    if (activeJobId) {
      progressToast?.update("Scan already running", "A library scan is already in progress.");
      progressToast?.setProgress(null);
    } else {
      progressToast?.setProgress(false);
      progressToast?.update(`${label} failed`, error.message);
    }
    window.setTimeout(() => progressToast?.remove(), 10000);
  } finally {
    state.libraryScanJobId = null;
    restoreScanButton();
  }
}

async function pollLibraryJob(jobId, progressToast) {
  while (true) {
    await sleep(900);
    const job = await api(`/api/libraries/scan/jobs/${encodeURIComponent(jobId)}`);
    progressToast?.setProgress(scanProgressPercent(job));
    progressToast?.update(scanProgressTitle(job), scanProgressDetail(job));
    if (job.status === "complete") return job.result || { status: "ok" };
    if (job.status === "error") throw new Error(job.error || job.detail || "Scan failed");
  }
}

function scanProgressTitle(job) {
  if (job.status === "queued") return "Scan queued";
  if (job.status === "complete") return "Scan complete";
  if (job.status === "error") return "Scan failed";
  return scanStepLabel(job.step);
}

function scanStepLabel(step) {
  return {
    starting: "Starting scan",
    pruning: "Cleaning catalog",
    discovering: "Finding media",
    cataloging: "Cataloging media",
    repairing: "Repairing metadata",
    albums: "Merging album splits",
    episodes: "Fetching episode names",
    artwork: "Updating artwork",
    deduplicating: "Finding duplicates",
    cataloged: "Catalog scan complete",
    ai_labels: "Cleaning labels with AI",
    staging: "Preparing scan",
    publishing: "Publishing catalog",
    complete: "Scan complete",
  }[step] || "Scanning libraries";
}

function scanProgressPercent(job) {
  if (job.status === "complete") return 100;
  if (job.status === "error") return false;
  if (Number(job.total) > 0 && Number(job.current) >= 0) {
    return Math.min(99, (Number(job.current) / Number(job.total)) * 100);
  }
  if (job.status === "queued") return 2;
  return null;
}

function scanProgressDetail(job) {
  const parts = [];
  if (job.detail) parts.push(job.detail);
  if (Number(job.total) > 0 && Number(job.current) >= 0) {
    const count = `${Math.min(Number(job.current), Number(job.total))}/${Number(job.total)}`;
    parts.push(job.step === "ai_labels" ? `${count} titles` : count);
  }
  return parts.join(" · ");
}

function libraryJobSummary(result) {
  const mediaCount = result.media ?? result.imported ?? 0;
  const parts = [`${pluralize(mediaCount, "media", "media")}`];
  if (Object.prototype.hasOwnProperty.call(result, "new_movies")) {
    parts.push(`${pluralize(Number(result.new_movies || 0), "new movie")} added`);
  }
  if (Number(result.subtitles || 0) > 0) parts.push(pluralize(result.subtitles, "subtitle"));
  if (Number(result.episode_titles || 0) > 0) parts.push(`${pluralize(result.episode_titles, "episode title")} scraped`);
  if (Number(result.artwork || 0) > 0) parts.push(`${pluralize(result.artwork, "art item")} copied`);
  if (Number(result.repairs || 0) > 0) parts.push(`${pluralize(result.repairs, "catalog fix")} applied`);
  if (Number(result.album_repairs || 0) > 0) parts.push(`${pluralize(result.album_repairs, "album split")} merged`);
  if (Number(result.ai_labels || 0) > 0) parts.push(`${pluralize(result.ai_labels, "AI label")} cleaned`);
  if (Number(result.ai_label_metadata || 0) > 0) parts.push(`${pluralize(result.ai_label_metadata, "synopsis", "synopses")} refreshed`);
  if (Number(result.ai_label_artwork || 0) > 0) parts.push(`${pluralize(result.ai_label_artwork, "artwork item")} fetched`);
  if (Number(result.ai_label_requeued || 0) > 0) parts.push(`${pluralize(result.ai_label_requeued, "label")} rechecked`);
  if (Number(result.ai_label_errors || 0) > 0) parts.push(`${pluralize(result.ai_label_errors, "AI label batch")} failed`);
  if (Number(result.pruned || 0) > 0) parts.push(`${pluralize(result.pruned, "ignored file")} pruned`);
  if (Number(result.duplicates || 0) > 0) parts.push(`${pluralize(result.duplicates, "duplicate")} hidden`);
  if (result.error) parts.push(result.error);
  return parts.join(", ");
}

async function createDownload(event) {
  event.preventDefault();
  await withLoading("Queueing import", async () => {
    await api("/api/downloads", {
      method: "POST",
      body: JSON.stringify({
        url: el("download-url").value,
        target: el("download-target").value,
        filename: el("download-filename").value || null,
      }),
    });
    el("download-url").value = "";
    el("download-filename").value = "";
    showToast("Import queued");
    await Promise.all([loadSidebarCounts(), loadNotifications({ silent: true })]);
    await loadDownloads();
  });
}

async function loadDownloads() {
  return withLoading("Loading imports", async () => {
    const data = await api("/api/downloads");
    const list = el("downloads-list");
    list.innerHTML = "";
    for (const download of data.items) {
      const row = document.createElement("div");
      row.className = "download-row";
      const progress = download.bytes_total
        ? `${Math.round((download.bytes_downloaded / download.bytes_total) * 100)}%`
        : `${formatBytes(download.bytes_downloaded)}`;
      row.innerHTML = `
        <div>
          <strong>${escapeHtml(download.filename)}</strong>
          <small>${escapeHtml(download.status)} · ${progress}</small>
        </div>
        <small>${escapeHtml(download.target)}</small>
      `;
      list.appendChild(row);
    }
  });
}

async function closePlayer() {
  if (!state.playerOpen) return;
  const player = currentPlayerElement();
  state.closingPlayer = true;
  clearFullscreenControlsTimer();
  await savePlaybackProgress("stop", player);
  destroyHls();
  el("video-player").onpause = null;
  el("audio-player").onpause = null;
  el("video-player").pause();
  el("audio-player").pause();
  el("video-player").removeAttribute("src");
  el("audio-player").removeAttribute("src");
  restorePlayerElements();
  el("audio-stage").innerHTML = "";
  el("audio-stage").classList.add("hidden");
  closeSubtitleDialog();
  if (el("player-dialog").open) el("player-dialog").close();
  state.playerOpen = false;
  state.playerMinimized = false;
  state.playerStageHover = false;
  state.selectedSubtitleId = null;
  clearPlayerStageClickTimer();
  state.selected = null;
  state.selectedAudioTrackIndex = 0;
  state.playbackMode = "direct";
  state.selectedProgress = null;
  state.playbackStarted = false;
  state.closingPlayer = false;
  state.currentPlayback = null;
  state.startFreshPlayback = false;
  state.musicQueue = { items: [], originalItems: [], index: -1, shuffle: false, source: "" };
  resetMusicQueueSearch();
  renderMusicPlayerControls();
  updateCustomPlayerBar();
  updateSubtitleSidebar();
  toggleSubtitleTools(true);
  renderResumeSurfaces(null);
  if (state.view === "dashboard") loadDashboard();
}

function formatEpisodeCode(item) {
  if (!item.season_number && !item.episode_number) return "";
  const season = String(item.season_number || 0).padStart(2, "0");
  const episode = String(item.episode_number || 0).padStart(2, "0");
  return `S${season}E${episode}`;
}

function labelForFilter(key) {
  return {
    genre: "Genre",
    tag: "Tag",
    collection: "Collection",
    year: "Year",
    library: "Library",
    show: "Series",
    artist: "Artist",
    album: "Album",
    added_within_days: "Added",
  }[key] || key;
}

function pluralize(count, singular, plural = `${singular}s`) {
  const value = Number(count || 0);
  return `${value} ${value === 1 ? singular : plural}`;
}

function formatNumber(value) {
  return new Intl.NumberFormat().format(Number(value || 0));
}

function formatCompactCount(value) {
  const count = Number(value || 0);
  return new Intl.NumberFormat(undefined, {
    notation: count >= 1000 ? "compact" : "standard",
    maximumFractionDigits: count >= 1000 ? 1 : 0,
  }).format(count);
}

function formatSubtitleDownloads(value) {
  const count = Number(value);
  if (!Number.isFinite(count) || count <= 0) return "no count";
  const formatted = new Intl.NumberFormat(undefined, {
    notation: count >= 1000 ? "compact" : "standard",
    maximumFractionDigits: count >= 1000 ? 1 : 0,
  }).format(count);
  return `${formatted} dl`;
}

function seriesMetaLine(show) {
  return `${pluralize(show?.season_count || 0, "season")} · ${pluralize(show?.episode_count || 0, "episode")}`;
}

function formatDate(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function formatDateTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${minutes}:${String(secs).padStart(2, "0")}`;
}

function formatRuntime(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.round((total % 3600) / 60);
  if (hours && minutes) return `${hours}hr ${minutes}min`;
  if (hours) return `${hours}hr`;
  return `${minutes}min`;
}

function sleep(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function debounce(fn, ms) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

function formatBytes(bytes) {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit ? 1 : 0)} ${units[unit]}`;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

boot();
