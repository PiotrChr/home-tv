#!/usr/bin/env node
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { spawn } from "node:child_process";
import path from "node:path";

const repoRoot = process.cwd();
const scriptPath = process.argv[2] || "docs/media/narration/home-tv-overview-script.json";
const generatedDir = process.argv[3] || "docs/media/narration/generated";
const outputPath = process.argv[4] || "docs/media/narration/generated/home-tv-overview-narration.wav";

function run(command, args) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("close", (code) => {
      if (code === 0) resolve(stdout);
      else reject(new Error(`${command} exited ${code}: ${stderr || stdout}`));
    });
  });
}

function quoteConcatPath(file) {
  return `file '${file.replaceAll("'", "'\\''")}'`;
}

async function main() {
  const script = JSON.parse(await readFile(path.resolve(repoRoot, scriptPath), "utf8"));
  const manifestPath = path.resolve(repoRoot, generatedDir, "manifest.json");
  const manifest = JSON.parse(await readFile(manifestPath, "utf8"));
  const manifestById = new Map(manifest.sections.map((section) => [section.id, section]));
  const schedule = [];
  const concatFiles = [];
  let cursor = 0;

  await mkdir(path.resolve(repoRoot, generatedDir), { recursive: true });

  for (const section of script.sections) {
    const generated = manifestById.get(section.id);
    if (!generated) throw new Error(`Missing generated clip for ${section.id}`);
    const audioFile = path.resolve(repoRoot, generated.file);
    const audioDuration = Number(generated.duration_seconds);
    const targetDuration = Math.max(Number(section.target_seconds || 0), audioDuration);
    const holdAfter = Math.max(0, targetDuration - audioDuration);
    const start = cursor;
    concatFiles.push(audioFile);
    cursor += audioDuration;

    if (holdAfter > 0.05) {
      const silenceFile = path.resolve(repoRoot, generatedDir, `${section.id}-silence.wav`);
      await run("ffmpeg", [
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=channel_layout=mono:sample_rate=24000",
        "-t",
        holdAfter.toFixed(3),
        "-c:a",
        "pcm_s16le",
        silenceFile
      ]);
      concatFiles.push(silenceFile);
      cursor += holdAfter;
    }

    schedule.push({
      id: section.id,
      title: section.title,
      start_seconds: Number(start.toFixed(3)),
      voice_seconds: Number(audioDuration.toFixed(3)),
      hold_after_seconds: Number(holdAfter.toFixed(3)),
      end_seconds: Number(cursor.toFixed(3))
    });
  }

  const listFile = path.resolve(repoRoot, generatedDir, "concat-list.txt");
  await writeFile(listFile, `${concatFiles.map(quoteConcatPath).join("\n")}\n`);
  await run("ffmpeg", [
    "-hide_banner",
    "-loglevel",
    "error",
    "-y",
    "-f",
    "concat",
    "-safe",
    "0",
    "-i",
    listFile,
    "-ar",
    "48000",
    "-ac",
    "2",
    "-c:a",
    "pcm_s16le",
    path.resolve(repoRoot, outputPath)
  ]);

  const schedulePath = path.resolve(repoRoot, generatedDir, "schedule.json");
  await writeFile(schedulePath, `${JSON.stringify({ total_seconds: Number(cursor.toFixed(3)), sections: schedule }, null, 2)}\n`);
  console.log(JSON.stringify({ output: outputPath, schedule: path.relative(repoRoot, schedulePath), total_seconds: Number(cursor.toFixed(3)), sections: schedule }, null, 2));
}

main().catch((error) => {
  console.error(error.message);
  process.exit(1);
});
