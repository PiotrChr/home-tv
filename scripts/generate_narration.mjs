#!/usr/bin/env node
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { spawn } from "node:child_process";
import path from "node:path";

const repoRoot = process.cwd();
const scriptPath = process.argv[2] || "docs/media/narration/home-tv-overview-script.json";
const outputDir = process.argv[3] || "docs/media/narration/generated";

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

function slug(index, section) {
  return `${String(index + 1).padStart(2, "0")}-${section.id.replace(/^\d+-/, "")}`;
}

async function speech(section, config, destination) {
  const apiKey = process.env.OPENAI_API_KEY;
  if (!apiKey) {
    throw new Error("OPENAI_API_KEY is required to generate high-quality narration.");
  }
  const response = await fetch("https://api.openai.com/v1/audio/speech", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${apiKey}`,
      "Content-Type": "application/json"
    },
    body: JSON.stringify({
      model: config.model,
      voice: config.voice,
      input: section.script,
      instructions: config.instructions,
      response_format: config.format || "wav"
    })
  });
  if (!response.ok) {
    const text = await response.text();
    throw new Error(`TTS failed for ${section.id}: ${response.status} ${text}`);
  }
  const bytes = Buffer.from(await response.arrayBuffer());
  await writeFile(destination, bytes);
}

async function duration(file) {
  const output = await run("ffprobe", [
    "-hide_banner",
    "-loglevel",
    "error",
    "-show_entries",
    "format=duration",
    "-of",
    "default=noprint_wrappers=1:nokey=1",
    file
  ]);
  return Number.parseFloat(output.trim());
}

async function main() {
  const data = JSON.parse(await readFile(path.resolve(repoRoot, scriptPath), "utf8"));
  await mkdir(path.resolve(repoRoot, outputDir), { recursive: true });
  const manifest = [];

  for (const [index, section] of data.sections.entries()) {
    const base = slug(index, section);
    const audioPath = path.resolve(repoRoot, outputDir, `${base}.wav`);
    process.stderr.write(`Generating ${base}... `);
    await speech(section, data.voice, audioPath);
    const seconds = await duration(audioPath);
    process.stderr.write(`${seconds.toFixed(2)}s\n`);
    manifest.push({
      id: section.id,
      title: section.title,
      target_seconds: section.target_seconds,
      duration_seconds: Number(seconds.toFixed(3)),
      file: path.relative(repoRoot, audioPath)
    });
  }

  const manifestPath = path.resolve(repoRoot, outputDir, "manifest.json");
  await writeFile(manifestPath, `${JSON.stringify({ generated_at: new Date().toISOString(), sections: manifest }, null, 2)}\n`);
  console.log(JSON.stringify({ manifest: path.relative(repoRoot, manifestPath), sections: manifest }, null, 2));
}

main().catch((error) => {
  console.error(error.message);
  process.exit(1);
});
