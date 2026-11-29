import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = fs.readFileSync(new URL("../../static/uploader.js", import.meta.url), "utf8");
const context = { globalThis: {}, console };
context.globalThis = context;
vm.createContext(context);
vm.runInContext(source, context);
const up = context.miseUploader;

test("a 20 MB file is three chunks and the last one is the remainder", () => {
  const plan = JSON.parse(JSON.stringify(up.chunkPlan(20 * 1024 * 1024, up.CHUNK_BYTES)));
  assert.deepEqual(
    plan.map((part) => [part.offset, part.length]),
    [
      [0, up.CHUNK_BYTES],
      [up.CHUNK_BYTES, up.CHUNK_BYTES],
      [up.CHUNK_BYTES * 2, 4 * 1024 * 1024],
    ],
  );
});

function jsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

test("a 503 on the first chunk is sent again and the file still completes", async () => {
  const calls = [];
  let puts = 0;
  const fetchImpl = async (url, options) => {
    calls.push(`${options.method} ${url}`);
    if (url.endsWith("/init")) {
      return jsonResponse(200, { upload_id: "abc", chunk_bytes: 4 });
    }
    if (options.method === "PUT") {
      puts += 1;
      if (puts === 1) return jsonResponse(503, {});
      return jsonResponse(200, { received: 4 });
    }
    return jsonResponse(200, { accepted: 1, rejected: [] });
  };
  const file = { name: "a.jpg", size: 4, slice: () => "abcd" };
  const body = await up.uploadFile(file, {
    galleryId: 7,
    sectionId: null,
    fetchImpl,
    retryDelay: 0,
  });
  assert.equal(body.accepted, 1);
  assert.deepEqual(calls, [
    "POST /admin/galleries/7/uploads/init",
    "PUT /admin/galleries/7/uploads/abc?offset=0",
    "PUT /admin/galleries/7/uploads/abc?offset=0",
    "POST /admin/galleries/7/uploads/abc/complete",
  ]);
});

test("three files stay in flight while the rest wait", async () => {
  let active = 0;
  let peak = 0;
  const release = [];
  const fetchImpl = (url) => {
    if (String(url).endsWith("/init")) {
      active += 1;
      peak = Math.max(peak, active);
      return new Promise((resolve) => {
        release.push(() => {
          active -= 1;
          resolve(jsonResponse(200, { upload_id: "id", chunk_bytes: 4 }));
        });
      });
    }
    if (String(url).includes("/complete")) return Promise.resolve(jsonResponse(200, { accepted: 1 }));
    return Promise.resolve(jsonResponse(200, { received: 1 }));
  };
  const files = [1, 2, 3, 4, 5, 6].map((n) => ({
    name: `${n}.jpg`,
    size: 1,
    slice: () => "x",
  }));
  const pending = up.uploadAll(files, { galleryId: 1, fetchImpl, retryDelay: 0 });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(peak, up.CONCURRENCY);
  assert.equal(release.length, up.CONCURRENCY);
  while (release.length) {
    const batch = release.splice(0);
    batch.forEach((go) => go());
    await new Promise((resolve) => setImmediate(resolve));
  }
  const results = await pending;
  assert.equal(results.length, 6);
  assert.equal(results.filter((item) => item.body && item.body.accepted).length, 6);
});
