import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { authenticate } from "../unifi/cams/eufy/authenticate.mjs";

const freshSession = { accountUserId: "account", openudid: "device", countryCode: "US" };

function mockSdk({ fail = false } = {}) {
  const calls = [];
  class FileSessionStore {
    constructor(path) { this.path = path; }
    load() {
      try { return JSON.parse(readFileSync(this.path, "utf8")); }
      catch (error) { if (error.code === "ENOENT") return null; throw error; }
    }
    save(session) {
      writeFileSync(this.path, JSON.stringify(session), { mode: 0o600 });
    }
  }
  class MemorySessionStore {
    load() { return this.session; }
    save(session) { this.session = session; }
  }
  class EufyMega extends EventEmitter {
    constructor(options) { super(); this.options = options; calls.push(options); }
    async login() {
      if (fail) throw new Error("Rejected");
      return { status: "captcha", image: "fixture-captcha" };
    }
    async solveCaptcha(answer) {
      assert.equal(answer, "answer");
      return { status: "2fa" };
    }
    async submitVerifyCode(code) {
      assert.equal(code, "654321");
      this.options.store.save(freshSession);
      return { status: "ok" };
    }
    async getDevices() {
      return [{ sn: "OTHER", name: "Other" }, { sn: "GARAGE", name: "Garage" }];
    }
    async disconnect() { calls.push("disconnected"); }
  }
  return {
    calls, FileSessionStore, MemorySessionStore, EufyMega,
    LoginStatus: { Ok: "ok", Captcha: "captcha", TwoFactor: "2fa" },
  };
}

function promptFor(fields) {
  return {
    ask: async key => fields[key],
    password: async () => "fixture-password",
    captcha: async image => { assert.equal(image, "fixture-captcha"); return "answer"; },
    show: () => {},
  };
}

test("first sign-in completes CAPTCHA and 2FA and saves the chosen camera", async () => {
  const path = mkdtempSync(join(tmpdir(), "eufy-auth-test-"));
  try {
    const sdk = mockSdk();
    await authenticate(sdk, { stateDir: path }, promptFor({
      "Eufy account email: ": "fixture@example.invalid",
      "Account country code (two letters): ": "us",
      "Eufy verification code: ": "654321",
      "Camera number: ": "2",
    }));
    assert.equal(sdk.calls[0].email, "fixture@example.invalid");
    assert.equal(sdk.calls[0].password, "fixture-password");
    assert.equal(sdk.calls[0].countryCode, "US");
    assert.equal(sdk.calls[1], "disconnected");
    assert.equal(readFileSync(join(path, "camera-id"), "utf8").trim(), "GARAGE");
    assert.deepEqual(JSON.parse(readFileSync(join(path, "eufy-session.json"), "utf8")), freshSession);
    for (const file of ["camera-id", "eufy-session.json"]) {
      assert.equal(statSync(join(path, file)).mode & 0o777, 0o600);
    }
  } finally {
    rmSync(path, { recursive: true });
  }
});

test("failed refresh leaves the previous camera and session untouched", async () => {
  const path = mkdtempSync(join(tmpdir(), "eufy-auth-test-"));
  try {
    const previous = { ...freshSession, openudid: "existing" };
    writeFileSync(join(path, "eufy-session.json"), JSON.stringify(previous), { mode: 0o600 });
    writeFileSync(join(path, "camera-id"), "GARAGE\n", { mode: 0o600 });
    const sdk = mockSdk({ fail: true });
    await assert.rejects(
      authenticate(sdk, { stateDir: path, email: "fixture@example.invalid" }, promptFor({})),
      /Rejected/,
    );
    assert.equal(sdk.calls[0].openudid, "existing");
    assert.equal(sdk.calls[1], "disconnected");
    assert.equal(readFileSync(join(path, "camera-id"), "utf8").trim(), "GARAGE");
    assert.deepEqual(JSON.parse(readFileSync(join(path, "eufy-session.json"), "utf8")), previous);
  } finally {
    rmSync(path, { recursive: true });
  }
});
