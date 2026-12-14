// Runs semantic-release (config: release.config.cjs, from the working directory) and
// hands its result to the workflow's later steps through GITHUB_OUTPUT.
import { appendFileSync } from "node:fs";
import semanticRelease from "semantic-release";

const next = (await semanticRelease())?.nextRelease;
const out = { new_release_published: String(Boolean(next)) };
if (next) {
  const [major, minor] = next.version.split(".");
  out.new_release_version = next.version;
  out.new_release_major_version = major;
  out.new_release_minor_version = minor;
}
const lines = Object.entries(out).map(([k, v]) => `${k}=${v}\n`).join("");
if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, lines);
else process.stdout.write(lines);
