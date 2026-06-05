#!/usr/bin/env node
import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const repoRoot = process.cwd();
const baseUrl = process.env.HOME_TV_URL || "https://hometv.home";
const username = process.env.HOME_TV_CAPTURE_USERNAME || "codex-capture";
const password = process.env.HOME_TV_CAPTURE_PASSWORD;
const schedulePath = process.env.HOME_TV_SCHEDULE || "docs/media/narration/generated/schedule.json";
const downloadsDir = process.env.HOME_TV_DOWNLOADS_DIR || path.join(os.homedir(), "Downloads");
const workDir = process.env.HOME_TV_VIDEO_WORKDIR || path.join(downloadsDir, "home-tv-overview-work");
const rawVideoPath = process.env.HOME_TV_RAW_VIDEO || path.join(downloadsDir, "home-tv-overview-2026-06-05-raw.webm");
const timingPath = process.env.HOME_TV_RECORD_TIMING || path.join(downloadsDir, "home-tv-overview-2026-06-05-timing.json");
const screenshotDir = process.env.HOME_TV_SCREENSHOT_DIR || "docs/media/screenshots";
const playwrightModule = process.env.PLAYWRIGHT_MODULE || "/tmp/hometv-capture-tooling/node_modules/playwright/index.mjs";

if (!password) {
  throw new Error("HOME_TV_CAPTURE_PASSWORD is required.");
}

const { chromium } = await import(playwrightModule);
const schedule = JSON.parse(await readFile(path.resolve(repoRoot, schedulePath), "utf8"));
await mkdir(workDir, { recursive: true });
await mkdir(path.resolve(repoRoot, screenshotDir), { recursive: true });

const browser = await chromium.launch({ headless: true });

function fullUrl(route = "/") {
  return new URL(route, baseUrl).toString();
}

async function wait(ms) {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

async function authState() {
  const context = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1920, height: 1080 } });
  const page = await context.newPage();
  await page.goto(fullUrl("/"), { waitUntil: "domcontentloaded" });
  if (await page.locator("#auth:not(.hidden)").count()) {
    await page.locator("#username").fill(username);
    await page.locator("#password").fill(password);
    await page.locator("#auth-submit").click();
  }
  await page.waitForSelector("#app:not(.hidden)", { timeout: 30000 });
  const statePath = path.join(workDir, "storage-state.json");
  await context.storageState({ path: statePath });
  await context.close();
  return statePath;
}

async function clickIfVisible(page, selector, timeout = 1000) {
  const locator = page.locator(selector).first();
  try {
    await locator.waitFor({ state: "visible", timeout });
    await locator.click();
    return true;
  } catch {
    return false;
  }
}

async function fillIfVisible(page, selector, value, timeout = 1000) {
  const locator = page.locator(selector).first();
  try {
    await locator.waitFor({ state: "visible", timeout });
    await locator.fill(value);
    return true;
  } catch {
    return false;
  }
}

async function screenshot(page, filename) {
  await page.screenshot({
    path: path.resolve(repoRoot, screenshotDir, filename),
    fullPage: false
  });
}

async function nav(page, selector, visibleSelector) {
  await page.locator(selector).click();
  if (visibleSelector) await page.waitForSelector(visibleSelector, { timeout: 30000 });
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.waitForTimeout(700);
}

async function clickTarget(locator) {
  await locator.scrollIntoViewIfNeeded();
  await locator.click();
}

async function closeOverlays(page) {
  await page.keyboard.press("Escape").catch(() => {});
  await clickIfVisible(page, "#close-list-dialog", 300);
  await clickIfVisible(page, "#close-recommend-dialog", 300);
  await clickIfVisible(page, "#close-player", 300);
  await clickIfVisible(page, "#media-detail-content [data-action='close']", 300);
  await page.waitForTimeout(300);
}

async function openMovieDetail(page) {
  await nav(page, '.nav[data-kind="movie"]', "#library-view:not(.hidden) #grid .media-card");
  const preferred = page.locator('#grid article.media-card:has-text("Aguirre The Wrath Of God")').first();
  if (await preferred.count()) {
    await clickTarget(preferred);
  } else {
    await clickTarget(page.locator("#grid article.media-card").first());
  }
  await page.waitForSelector("#media-detail-dialog[open]", { timeout: 30000 });
  await page.waitForTimeout(900);
}

function sectionById(id) {
  const section = schedule.sections.find((item) => item.id === id);
  if (!section) throw new Error(`Missing schedule section ${id}`);
  return section;
}

async function runSection(page, id, startedAt, action) {
  const section = sectionById(id);
  console.error(`Section ${id}: ${section.title}`);
  await action();
  const elapsed = Date.now() - startedAt;
  const target = section.end_seconds * 1000;
  const remaining = Math.max(0, target - elapsed);
  if (remaining > 0) await wait(remaining);
}

async function waitUntilSchedule(startedAt, seconds) {
  const remaining = Math.max(0, seconds * 1000 - (Date.now() - startedAt));
  if (remaining > 0) await wait(remaining);
}

const storageState = await authState();
const videoDir = path.join(workDir, "video");
await mkdir(videoDir, { recursive: true });

const context = await browser.newContext({
  storageState,
  ignoreHTTPSErrors: true,
  viewport: { width: 1920, height: 1080 },
  deviceScaleFactor: 1,
  recordVideo: { dir: videoDir, size: { width: 1920, height: 1080 } }
});
const pageCreatedAt = Date.now();
const page = await context.newPage();
await page.goto(fullUrl("/"), { waitUntil: "domcontentloaded" });
await page.waitForSelector("#app:not(.hidden)", { timeout: 30000 });
await page.waitForTimeout(1200);
const startedAt = Date.now();

await runSection(page, "01-dashboard", startedAt, async () => {
  await nav(page, '.nav[data-view="dashboard"]', "#dashboard-view:not(.hidden)");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.waitForTimeout(800);
  await screenshot(page, "01-dashboard.png");
  await page.mouse.wheel(0, 520);
  await page.waitForTimeout(1000);
});

await runSection(page, "02-global-search", startedAt, async () => {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.locator("#search").fill("Matrix");
  await page.waitForSelector("#global-search-panel:not(.hidden)", { timeout: 15000 });
  await page.waitForTimeout(1800);
  await screenshot(page, "02-global-search.png");
});

await runSection(page, "03-movies", startedAt, async () => {
  await page.locator("#search").fill("");
  await page.keyboard.press("Escape");
  await openMovieDetail(page);
  await screenshot(page, "03-movie-recap.png");
});

await runSection(page, "04-player-subtitles", startedAt, async () => {
  await page.locator("#media-detail-content [data-action='play']").click();
  await page.waitForSelector("#player-dialog[open]", { timeout: 30000 });
  await page.waitForTimeout(2500);
  await screenshot(page, "04-player-controls.png");
  await fillIfVisible(page, "#subtitle-languages", "en,pl", 1000);
  await clickIfVisible(page, "#subtitle-search button[type='submit']", 1000);
  try {
    await page.waitForSelector("#subtitle-results .subtitle-result", { timeout: 18000 });
    await page.waitForTimeout(1200);
    const download = page.locator("#subtitle-results .subtitle-download-button").first();
    if (await download.count()) {
      await download.click();
      await page.waitForTimeout(2500);
    }
    const localSubtitle = page.locator("#subtitle-list .subtitle-row button").first();
    if (await localSubtitle.count()) await localSubtitle.click();
  } catch {
    await page.waitForTimeout(1500);
  }
  await waitUntilSchedule(startedAt, sectionById("04-player-subtitles").end_seconds - 8);
  await page.mouse.click(24, 24);
  await page.waitForTimeout(1200);
});

await runSection(page, "05-series", startedAt, async () => {
  await nav(page, '.nav[data-view="series"]', "#series-view:not(.hidden)");
  const preferred = page.locator('#series-grid article.media-card:has-text("Game of Thrones")').first();
  if (await preferred.count()) await clickTarget(preferred);
  else await clickTarget(page.locator("#series-grid article.media-card").first());
  await page.waitForSelector("#series-detail:not(.hidden)", { timeout: 30000 });
  await page.waitForTimeout(1200);
  await screenshot(page, "05-series-detail.png");
});

await runSection(page, "06-music", startedAt, async () => {
  await nav(page, '.nav[data-kind="music"]', "#library-view:not(.hidden) #grid .media-card");
  const album = page.locator('#grid article.media-card:has-text("Chinese Democracy")').first();
  if (await album.count()) await clickTarget(album);
  else await clickTarget(page.locator("#grid article.media-card").first());
  await page.waitForSelector("#album-detail:not(.hidden)", { timeout: 30000 });
  await page.waitForTimeout(900);
  await clickIfVisible(page, "#album-detail [data-action='play']", 1000);
  await page.waitForSelector("#player-dialog[open]", { timeout: 30000 });
  await page.waitForSelector("#music-queue-panel:not(.hidden)", { timeout: 15000 });
  await page.waitForTimeout(1500);
  await fillIfVisible(page, "#music-queue-search", "dreams", 1000);
  try {
    await page.waitForSelector("#music-queue-search-results .queue-search-result", { timeout: 10000 });
    await page.waitForTimeout(600);
    await page.locator("#music-queue-search-results .queue-search-result").first().click();
  } catch {
    await page.waitForTimeout(600);
  }
  await clickIfVisible(page, "#music-shuffle", 1000);
  await page.waitForTimeout(900);
  await screenshot(page, "06-music-album-queue.png");
  await clickIfVisible(page, "#close-player", 500);
});

await runSection(page, "07-catalog-lists", startedAt, async () => {
  await closeOverlays(page);
  await nav(page, '.nav[data-view="catalog"]', "#catalog-view:not(.hidden) #catalog-sections .catalog-section");
  await page.waitForTimeout(1000);
  await screenshot(page, "07-catalog.png");
  const drama = page.locator('#catalog-sections .catalog-section:has-text("Genres") button:has-text("Drama")').first();
  if (await drama.count()) {
    await drama.click();
    await page.waitForSelector("#library-view:not(.hidden) #grid .media-card", { timeout: 30000 });
    await page.waitForTimeout(900);
  }
  await nav(page, '.nav[data-view="lists"]', "#lists-view:not(.hidden)");
  await page.waitForTimeout(1000);
  await screenshot(page, "08-lists.png");
  await nav(page, '.nav[data-kind="movie"]', "#library-view:not(.hidden) #grid .media-card");
  const action = page.locator('#grid article.media-card:has-text("Aguirre The Wrath Of God") .list-action').first();
  if (await action.count()) {
    await clickTarget(action);
    await page.waitForSelector("#list-dialog[open]", { timeout: 15000 });
    await page.waitForTimeout(900);
    const option = page.locator("#list-options .list-option").first();
    if (await option.count()) {
      await option.click();
      await page.waitForTimeout(1400);
    }
    await clickIfVisible(page, "#close-list-dialog", 1000);
  }
});

await runSection(page, "08-people-notifications-settings", startedAt, async () => {
  await closeOverlays(page);
  await nav(page, '.nav[data-view="people"]', "#people-view:not(.hidden)");
  await fillIfVisible(page, "#people-search", "codex", 1000);
  await page.waitForTimeout(1200);
  await screenshot(page, "09-people.png");
  const profile = page.locator('#users-list .social-row:has-text("codex-friend")').first();
  if (await profile.count()) {
    await profile.click();
    await page.waitForSelector("#user-profile-view:not(.hidden)", { timeout: 15000 });
    await page.waitForTimeout(900);
    await screenshot(page, "09b-profile.png");
  }
  await clickIfVisible(page, "#notification-bell", 1000);
  await page.waitForTimeout(1000);
  await screenshot(page, "10-notifications.png");
  await clickIfVisible(page, "#all-notifications-link", 1000);
  await page.waitForTimeout(600);
  await nav(page, '.nav[data-view="settings"]', "#settings-view:not(.hidden)");
});

await runSection(page, "09-admin", startedAt, async () => {
  await closeOverlays(page);
  if (await page.locator('.nav[data-view="downloads"]').count()) {
    await nav(page, '.nav[data-view="downloads"]', "#downloads-view:not(.hidden)");
    await screenshot(page, "11-imports.png");
  }
  if (await page.locator('.nav[data-view="metrics"]').count()) {
    await nav(page, '.nav[data-view="metrics"]', "#metrics-view:not(.hidden)");
    await page.waitForTimeout(1200);
    await screenshot(page, "12-metrics.png");
  }
});

await runSection(page, "10-close", startedAt, async () => {
  await closeOverlays(page);
  await nav(page, '.nav[data-view="dashboard"]', "#dashboard-view:not(.hidden)");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.waitForTimeout(1400);
});

await page.waitForTimeout(1000);
const video = page.video();
await context.close();
const capturedPath = await video.path();
await copyFile(capturedPath, rawVideoPath);
await browser.close();

const endedAt = Date.now();
const timing = {
  base_url: baseUrl,
  raw_video: rawVideoPath,
  pre_roll_seconds: Number(((startedAt - pageCreatedAt) / 1000).toFixed(3)),
  recorded_schedule_seconds: schedule.total_seconds,
  wall_seconds_after_start: Number(((endedAt - startedAt) / 1000).toFixed(3)),
  created_at: new Date().toISOString()
};
await writeFile(timingPath, `${JSON.stringify(timing, null, 2)}\n`);
console.log(JSON.stringify(timing, null, 2));
