// npm start: runs each platform's apply script one after another, unattended.
// A failure on one platform never stops the next. They never run in parallel:
// all scripts share guard_state.json (daily limits), which isn't safe to write
// from two scripts at once.
//
//   npm start            Naukri, LinkedIn, then Indeed
//   npm run linkedin     one platform only (naukri | linkedin | indeed)
//   npm run check        checks the setup without applying to anything
const { spawn, spawnSync } = require("child_process");
const fs = require("fs");
const path = require("path");

const ROOT = __dirname;
// Indeed is last: it waits for you to submit the applications it opened.
const PLATFORMS = ["naukri", "linkedin", "indeed"];

const venvPython = path.join(ROOT, ".venv", "Scripts", "python.exe");
const PYTHON = fs.existsSync(venvPython) ? venvPython : "py";
const ENV = {
  ...process.env,
  JOB_APPLY_UNATTENDED: "1",
  JOB_APPLY_NO_POST_RESERVE: "1", // no mailer pass here, so Easy Apply gets LinkedIn's whole daily limit
  PYTHONUTF8: "1",
  PYTHONIOENCODING: "utf-8",
  PYTHONUNBUFFERED: "1",
};

const args = process.argv.slice(2);
const checkOnly = args.includes("--check");
const wanted = args.filter((a) => a !== "--check");
const unknown = wanted.filter((a) => !PLATFORMS.includes(a));
if (unknown.length) {
  console.error(`Unknown platform: ${unknown.join(", ")}. Use: ${PLATFORMS.join(", ")}`);
  process.exit(1);
}
const queue = wanted.length ? PLATFORMS.filter((p) => wanted.includes(p)) : PLATFORMS;

// Includes runs started by the 9 AM scheduled task or a .bat file.
function alreadyRunning() {
  const r = spawnSync("powershell", ["-NoProfile", "-Command",
    "Get-CimInstance Win32_Process -Filter \"Name like 'py%'\" | ForEach-Object { $_.CommandLine }"],
    { encoding: "utf8" });
  if (r.error || r.status !== 0) {
    console.error("Couldn't check for other running job scripts.");
    process.exit(1);
  }
  const m = r.stdout.match(/(naukri_apply|naukri_refresh_resume|linkedin_apply|linkedin_connect|linkedin_post_mailer|indeed_apply)\.py/);
  return m && m[0];
}

let child = null;
let stopped = false;
process.on("SIGINT", () => {
  stopped = true; // Ctrl+C also reaches the Python script; don't start the next one
  if (!child) process.exit(130);
});

function run(platform, log) {
  return new Promise((resolve) => {
    const notes = [];
    let tail = "";
    child = spawn(PYTHON, [`${platform}_apply.py`], { cwd: ROOT, env: ENV, stdio: ["ignore", "pipe", "pipe"] });
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (d) => {
      process.stdout.write(d);
      log.write(d);
      const lines = (tail + d).split(/\r?\n/);
      tail = lines.pop();
      notes.push(...lines.filter((l) => /^(Done\.|STOPPING)/.test(l)));
    });
    child.stderr.on("data", (d) => { process.stderr.write(d); log.write(d); });
    child.on("error", (e) => notes.push(`couldn't start: ${e.message}`));
    child.on("close", (code) => {
      child = null;
      if (code !== 0) notes.push(`ended with an error (exit code ${code}) -- see the messages above`);
      resolve(notes);
    });
  });
}

async function main() {
  const busy = alreadyRunning();
  if (checkOnly) {
    const r = spawnSync(PYTHON, ["-c",
      "from common.profile import Profile; from common import job_match, guard\n" +
      "import naukri_apply, linkedin_apply, indeed_apply\n" +
      "p = Profile.load(); print('Search terms:', ', '.join(job_match.search_terms(p)))\n" +
      "for s in ('naukri', 'linkedin', 'indeed'):\n" +
      "    print(f\"{s}: {guard._limit(s, 'searches', p)} searches / {guard._limit(s, 'views', p)} job pages a day; used today: {guard.usage_today(s)}; paused: {guard.paused(s)}\")\n"],
      { cwd: ROOT, env: ENV, stdio: "inherit" });
    console.log(`Would run: ${queue.join(" -> ")}`);
    console.log(busy ? `Running right now: ${busy}` : "No other job script is running.");
    process.exit(r.status === null ? 1 : r.status);
  }
  if (busy) {
    console.error(`${busy} is already running. Let it finish, then start again.`);
    process.exit(1);
  }

  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}`;
  const logName = `npm_run_${stamp}.log`;
  const log = fs.createWriteStream(path.join(ROOT, logName), { flags: "a" });
  const summary = [];
  for (const platform of queue) {
    if (stopped) break;
    const title = `\n===================== ${platform} =====================\n`;
    process.stdout.write(title);
    log.write(title);
    summary.push([platform, await run(platform, log)]);
  }
  if (!stopped) spawnSync(PYTHON, ["manual_todo.py"], { cwd: ROOT, env: ENV, stdio: "inherit" });

  console.log("\n===================== Summary =====================");
  for (const [platform, notes] of summary) console.log(`${platform}: ${notes.join(" | ") || "finished"}`);
  console.log(`Full log: ${logName}`);
  log.end();
  if (stopped) process.exitCode = 130;
}

main();
