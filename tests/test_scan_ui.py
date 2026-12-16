import shutil
import subprocess
from pathlib import Path

import pytest


def test_scan_reconnect_completion_refresh_and_failed_conversion_retry():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the browser function regression checks")
    source = Path(__file__).parents[1] / "hometv/static/app.js"
    script = r'''
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const source = fs.readFileSync(process.argv[1], "utf8");
function pick(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, "m"));
  assert(start >= 0, name);
  const rest = source.slice(start + 1);
  const next = rest.search(/\n(?:async )?function /);
  return source.slice(start, next < 0 ? source.length : start + 1 + next);
}
let sidebarCalls = 0, failSidebar = false;
const job = {id: "existing", status: "running"};
const context = {
  state: {libraryScanJobId: null, libraryScanPollBusy: false},
  isAdmin: () => true, setScanButtons: () => {},
  renderLibraryScanStatus(value) {context.state.libraryScanJob = value; context.state.libraryScanJobId = value?.status === "running" ? value.id : null;},
  api: async path => {
    if (path.includes("background=true")) throw {status: 409, detail: {job_id: "existing"}};
    if (path.endsWith("/jobs/existing")) return job;
    return {active_job: null, latest_job: {...job, status: "complete"}};
  },
  refreshCatalogRevision: async () => {},
  loadSidebarCounts: async () => {sidebarCalls++; if (failSidebar) throw Error("temporary disconnect");},
  loadCurrentView: async () => {},
};
vm.createContext(context);
for (const name of ["runLibraryJob", "refreshLibraryScanStatus", "mediaOptimizationCandidate"]) vm.runInContext(pick(name), context);
(async () => {
  await context.runLibraryJob("/api/libraries/scan", "Scan complete");
  assert.equal(context.state.libraryScanJobId, "existing", "409 must reconnect to the existing scan");
  failSidebar = true;
  await assert.rejects(context.refreshLibraryScanStatus());
  assert.equal(context.state.libraryScanCompletedId, undefined, "failed refresh must remain retryable");
  failSidebar = false;
  await context.refreshLibraryScanStatus();
  assert.equal(sidebarCalls, 2);
  assert.equal(context.state.libraryScanCompletedId, "existing");
  assert.equal(context.mediaOptimizationCandidate({kind: "movie", playback_optimization_candidate: 0, playback_conversion: {status: "error"}}), true);
  assert.equal(context.mediaOptimizationCandidate({kind: "music", playback_conversion: {status: "error"}}), false);
})().catch(error => {console.error(error); process.exit(1);});
'''
    subprocess.run([node, "-e", script, str(source)], check=True, capture_output=True, text=True)
