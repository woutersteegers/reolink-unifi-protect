// Interactive bootstrap for the authenticated state used by the stream adaptor.
import { mkdtempSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline/promises";
import { Writable } from "node:stream";
import { pathToFileURL } from "node:url";

export async function authenticate(sdk, options, prompt) {
  const { stateDir } = options;
  const sessionPath = join(stateDir, "eufy-session.json");
  const cameraPath = join(stateDir, "camera-id");
  const saved = new sdk.FileSessionStore(sessionPath);
  const previous = saved.load();
  const email = options.email || (await prompt.ask("Eufy account email: ")).trim();
  const countryCode = (options.countryCode || previous?.countryCode
    || (await prompt.ask("Account country code (two letters): ")).trim()).toUpperCase();
  if (!email || !/^[A-Z]{2}$/.test(countryCode)) {
    throw new Error("Enter an account email and a two-letter country code.");
  }
  const password = await prompt.password();
  if (!password) throw new Error("An account password is required.");

  const store = new sdk.MemorySessionStore();
  const client = new sdk.EufyMega({
    email, password, countryCode, store, openudid: previous?.openudid,
    autoRealtime: false,
    logger: { debug() {}, info() {}, warn() {}, error() {} },
  });
  client.on("error", () => {});
  try {
    let outcome = await client.login();
    while (outcome.status !== sdk.LoginStatus.Ok) {
      if (outcome.status === sdk.LoginStatus.Captcha) {
        outcome = await client.solveCaptcha(await prompt.captcha(outcome.image));
      } else if (outcome.status === sdk.LoginStatus.TwoFactor) {
        const code = await prompt.ask("Eufy verification code: ");
        outcome = await client.submitVerifyCode(code.trim());
      } else {
        throw new Error("Unexpected Eufy sign-in response.");
      }
    }

    const devices = await client.getDevices();
    let cameraId = options.cameraId;
    if (!cameraId) {
      try {
        const existing = readFileSync(cameraPath, "utf8").trim();
        if (devices.some(device => device.sn === existing)) cameraId = existing;
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
      }
    }
    if (!cameraId) {
      if (!devices.length) throw new Error("The account has no devices.");
      devices.forEach((device, index) => {
        prompt.show(`${index + 1}. ${device.name ?? device.sn} (${device.sn})`);
      });
      const index = Number((await prompt.ask("Camera number: ")).trim());
      if (!Number.isInteger(index) || index < 1 || index > devices.length) {
        throw new Error("Select a camera from the device list.");
      }
      cameraId = devices[index - 1].sn;
    }
    if (!devices.some(device => device.sn === cameraId)) {
      throw new Error("The selected device is unavailable in this account.");
    }
    const session = store.load();
    if (!session?.accountUserId || !session.openudid) {
      throw new Error("The SDK did not produce a reusable session.");
    }

    mkdirSync(stateDir, { recursive: true, mode: 0o700 });
    const staging = mkdtempSync(join(stateDir, ".eufy-auth-"));
    try {
      const stagedCamera = join(staging, "camera-id");
      writeFileSync(stagedCamera, `${cameraId}\n`, { mode: 0o600 });
      saved.save(session);
      renameSync(stagedCamera, cameraPath);
    } finally {
      rmSync(staging, { recursive: true, force: true });
    }
  } finally {
    await client.disconnect();
  }
}

async function main() {
  const [stateDir, moduleName, email, countryCode, cameraId] = process.argv.slice(2);
  if (!process.stdin.isTTY) throw new Error("Run Eufy authentication in a terminal.");

  let muted = false;
  const output = new Writable({
    write(chunk, encoding, done) {
      if (muted) done();
      else process.stdout.write(chunk, encoding, done);
    },
  });
  const input = createInterface({ input: process.stdin, output, terminal: true, historySize: 0 });
  const abort = new AbortController();
  input.on("close", () => abort.abort());
  const ask = question => input.question(question, { signal: abort.signal });
  try {
    const sdk = await import(moduleName);
    await authenticate(sdk, { stateDir, email, countryCode, cameraId }, {
      ask,
      show: line => console.log(line),
      async password() {
        process.stdout.write("Eufy account password: ");
        muted = true;
        try {
          return await ask("");
        } finally {
          muted = false;
          process.stdout.write("\n");
        }
      },
      async captcha(image) {
        const directory = mkdtempSync(join(tmpdir(), "eufy-captcha-"));
        try {
          const path = join(directory, "captcha.png");
          writeFileSync(path, Buffer.from(image.split(",")[1], "base64"), { mode: 0o600 });
          return (await ask(`Open ${path} and enter the CAPTCHA: `)).trim();
        } finally {
          rmSync(directory, { recursive: true, force: true });
        }
      },
    });
    console.log(`Saved the Eufy session and camera ID in ${stateDir}`);
  } finally {
    input.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(error => {
    console.error(error.name === "AbortError" ? "Eufy authentication cancelled." : error.message);
    process.exitCode = 1;
  });
}
