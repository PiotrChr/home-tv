// The infrastructure repository and OpenBao own runtime configuration.
const fs = require('node:fs');
const document = JSON.parse(fs.readFileSync(process.env.JOB_FILE, 'utf8'));
const job = document.Job ?? document;
const group = job.TaskGroups?.find(item => item.Name === 'home-tv');
const task = group?.Tasks?.find(item => item.Name === 'home-tv');
const structural = new Set([
  'HOME_TV_HOST', 'HOME_TV_PORT', 'HOME_TV_DATA_DIR', 'HOME_TV_TRANSCODE_DIR',
  'HOME_TV_MOVIES_DIR', 'HOME_TV_TV_DIR', 'HOME_TV_MUSIC_DIR',
  'HOME_TV_DOWNLOADS_DIR', 'HOME_TV_SUBTITLES_DIR',
  'HOME_TV_PUBLICATION_STAGING_ROOT', 'HOME_TV_SCAN_REQUEST_FILE',
]);
if (!task || task.Vault?.Role !== 'home-tv-prod' || task.Vault.Env !== false || task.Vault.DisableFile !== true) {
  throw new Error('Refusing to deploy without the Home TV OpenBao workload role');
}
const envTemplates = task.Templates?.filter(item => item.Envvars === true) ?? [];
for (const path of ['config/data/home-tv/prod/server', ...['session', 'opensubtitles', 'subdl', 'omdb', 'tmdb', 'ai', 'mail'].map(name => `secret/data/home-tv/prod/${name}`)]) {
  if (!envTemplates.some(item => item.EmbeddedTmpl?.includes(`secret "${path}"`))) {
    throw new Error('Refusing to deploy without the Home TV OpenBao runtime templates');
  }
}
if (Object.keys(task.Env ?? {}).some(name => !structural.has(name))) {
  throw new Error('Refusing to deploy a job with application settings outside OpenBao');
}
if (task.Env?.HOME_TV_PUBLICATION_STAGING_ROOT &&
    (task.Env.HOME_TV_PUBLICATION_STAGING_ROOT !== '/publication-ssd' ||
     !task.Config?.volumes?.includes('/mnt/home-tv-bulk1/home-tv-publication-ssd:/publication-ssd'))) {
  throw new Error('Refusing to deploy without the declared SSD publication mount');
}
if (group.Volumes?.transcodes?.Source !== 'home_tv_transcodes' ||
    !task.VolumeMounts?.some(item => item.Volume === 'transcodes' && item.Destination === '/transcodes') ||
    task.Env?.HOME_TV_TRANSCODE_DIR !== '/transcodes') {
  throw new Error('Refusing to deploy: authoritative Nomad job lacks the bulk transcode contract');
}
if (!process.env.HOME_TV_IMAGE || !Number.isSafeInteger(job.JobModifyIndex) || job.JobModifyIndex <= 0) {
  throw new Error('Image and authoritative job modify index are required');
}
task.Config.image = process.env.HOME_TV_IMAGE;
task.Config.force_pull = true;
fs.writeFileSync(process.env.JOB_FILE, JSON.stringify(document));
// Only the optimistic concurrency index is printed; the document stays private.
process.stdout.write(String(job.JobModifyIndex));
