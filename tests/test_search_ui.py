import shutil
import subprocess
from pathlib import Path

import pytest


def test_search_renders_partial_results_and_ignores_cancelled_requests():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for search UI regression checks")
    source = Path(__file__).parents[1] / "hometv/static/app.js"
    script = r'''
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const source = fs.readFileSync(process.argv[1], "utf8");
function pick(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, "m"));
  assert(start >= 0, name);
  const rest = source.slice(start + 1), next = rest.search(/\n(?:async )?function /);
  return source.slice(start, next < 0 ? source.length : start + 1 + next);
}
const input = {value: "Matrix", setAttribute() {}};
const panel = {innerHTML: "", hidden: true, querySelectorAll: () => []};
panel.classList = {remove: () => {panel.hidden = false;}, add: () => {panel.hidden = true;}};
const requests = [];
const context = {
  AbortController, URLSearchParams,
  state: {searchToken: 0, searchController: null, searchActiveIndex: -1, searchResults: {local: [], remote: []}},
  el: id => id === "search" ? input : panel,
  icons() {}, updateOverlayScrollLock() {}, escapeHtml: String,
  searchGroupMarkup: (label, items) => `${label}: ${items.map(x => x.title).join(",")}`,
  api(path, options) {
    const params = new URLSearchParams(path.split("?")[1]);
    return new Promise((resolve, reject) => requests.push({query: params.get("q"), scope: params.get("scope"), signal: options.signal, resolve, reject}));
  },
};
vm.createContext(context);
for (const name of ["cancelGlobalSearch", "runGlobalSearch", "globalSearchItems", "renderGlobalSearchResults", "closeGlobalSearchPanel"]) {
  vm.runInContext(pick(name), context);
}
const flush = () => new Promise(resolve => setImmediate(resolve));
const request = (query, scope) => requests.find(r => r.query === query && r.scope === scope);
(async () => {
  const first = context.runGlobalSearch("Matrix");
  request("Matrix", "local").resolve({local: [{title: "The Matrix"}]});
  await flush();
  assert(panel.innerHTML.includes("The Matrix"), "Library results must render while discovery is still pending");
  assert(panel.innerHTML.includes("Searching public results"));
  assert(!panel.innerHTML.includes("No matches"));
  request("Matrix", "remote").reject(Error("provider unavailable"));
  await first;
  assert(panel.innerHTML.includes("The Matrix"), "Provider failure must preserve local matches");
  assert(panel.innerHTML.includes("Public results unavailable"));

  input.value = "Alien";
  const second = context.runGlobalSearch("Alien");
  const remoteItem = {title: "Alien public result"};
  request("Alien", "remote").resolve({remote: [remoteItem]});
  await flush();
  context.state.searchActiveIndex = 0;
  request("Alien", "local").resolve({local: [{title: "Alien library result"}]});
  await second;
  assert.equal(context.globalSearchItems()[context.state.searchActiveIndex], remoteItem, "Late local matches must preserve the selected discovery item");

  input.value = "old";
  const old = context.runGlobalSearch("old");
  input.value = "new";
  const current = context.runGlobalSearch("new");
  assert(request("old", "remote").signal.aborted);
  request("new", "local").resolve({local: [{title: "Current result"}]});
  request("new", "remote").resolve({remote: []});
  await current;
  request("old", "local").resolve({local: [{title: "Stale result"}]});
  request("old", "remote").resolve({remote: [{title: "Stale public result"}]});
  await old;
  assert(panel.innerHTML.includes("Current result"));
  assert(!panel.innerHTML.includes("Stale"));

  input.value = "closing";
  const closing = context.runGlobalSearch("closing");
  const delayedToken = context.state.searchToken;
  context.closeGlobalSearchPanel();
  assert(request("closing", "local").signal.aborted);
  for (const scope of ["local", "remote"]) request("closing", scope).resolve({[scope]: [{title: "Late result"}]});
  await closing;
  assert(panel.hidden, "Dismissed search must stay closed when requests finish");
  const before = requests.length;
  await context.runGlobalSearch("closing", delayedToken);
  assert.equal(requests.length, before, "Dismissed debounce callbacks must not restart a search");

  input.value = "Up";
  const short = context.runGlobalSearch("Up");
  assert(!request("Up", "remote"), "Two-character queries only search the library");
  request("Up", "local").resolve({local: []});
  await short;
  assert(panel.innerHTML.includes("No matches"));
})().catch(error => {console.error(error); process.exit(1);});
'''
    subprocess.run([node, "-e", script, str(source)], check=True, capture_output=True, text=True)
