import assert from "node:assert/strict";
import test from "node:test";

const { AudioPlayer } = await import("../dist-tests/audio.js");
const { CameraRelayClient } = await import("../dist-tests/camera.js");

function installFakeAudioContext(decodeResolvers = []) {
  const scheduled = [];
  const active = [];
  let time = 10.0;
  let decodeIdx = 0;

  class FakeAudioContext {
    constructor() {
      this.state = "running";
      this.currentTime = time;
      this.destination = {};
    }
    async resume() {
      this.state = "running";
    }
    async close() {}
    createBuffer(_channels, length, sampleRate) {
      return {
        duration: length / sampleRate,
        copyToChannel() {},
      };
    }
    createBufferSource() {
      const src = {
        buffer: null,
        onended: null,
        stopped: false,
        startedAt: null,
        connect() {},
        disconnect() {},
        start(when) {
          this.startedAt = when;
          scheduled.push({ when, duration: this.buffer.duration, src: this });
        },
        stop() {
          this.stopped = true;
        },
      };
      active.push(src);
      return src;
    }
    decodeAudioData(buf) {
      const idx = decodeIdx++;
      if (decodeResolvers[idx]) {
        return decodeResolvers[idx](buf);
      }
      return Promise.resolve({ duration: 1.0 });
    }
  }

  globalThis.AudioContext = FakeAudioContext;
  return { scheduled, active };
}

test("AudioPlayer plays pcm_s16le sequentially and flush stops active sources", async () => {
  const { scheduled, active } = installFakeAudioContext();
  const player = new AudioPlayer();
  await player.enable();
  player.setLanguage("it");

  // 160 samples @ 16kHz -> 0.01s, voiced peak = 1000 >= 32
  const pcm = new Int16Array(160).fill(1000);
  const b64 = Buffer.from(pcm.buffer).toString("base64");
  const now = Date.now();

  const res = player.handleDetailed(
    {
      type: "audio",
      sequence: 1,
      language: "it",
      audio_format: "pcm_s16le",
      sample_rate: 16000,
      audio_b64: b64,
      created_at: new Date(now).toISOString(),
    },
    now
  );
  assert.deepEqual(res, { played: true, voiced: true });
  assert.equal(scheduled.length, 1);

  player.flush();
  assert.equal(active[0].stopped, true);
});

test("AudioPlayer preserves compressed audio/mpeg playback order even when later decode resolves first", async () => {
  let resolveFirst;
  let resolveSecond;
  const p1 = new Promise((r) => {
    resolveFirst = r;
  });
  const p2 = new Promise((r) => {
    resolveSecond = r;
  });

  const { scheduled } = installFakeAudioContext([() => p1, () => p2]);
  const player = new AudioPlayer();
  await player.enable();
  player.setLanguage("it");

  const mp3B64 = Buffer.from("ID3-chunk").toString("base64");
  const now = Date.now();
  const mkEv = (seq) => ({
    type: "audio",
    sequence: seq,
    language: "it",
    audio_format: "audio/mpeg",
    sample_rate: 24000,
    audio_b64: mp3B64,
    created_at: new Date(now).toISOString(),
  });

  player.handleDetailed(mkEv(1), now);
  player.handleDetailed(mkEv(2), now);

  // Resolve chunk 2 BEFORE chunk 1
  resolveSecond({ tag: "second", duration: 0.8 });
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(scheduled.length, 0, "second chunk must wait behind first decode");

  resolveFirst({ tag: "first", duration: 1.5 });
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(scheduled.length, 2);
  assert.equal(scheduled[0].src.buffer.tag, "first");
  assert.equal(scheduled[1].src.buffer.tag, "second");
  assert.equal(scheduled[1].when, scheduled[0].when + 1.5);
});

test("AudioPlayer flush drops pending async compressed decodes on disable/language switch", async () => {
  let resolveDecode;
  const p1 = new Promise((r) => {
    resolveDecode = r;
  });
  const { scheduled } = installFakeAudioContext([() => p1]);
  const player = new AudioPlayer();
  await player.enable();
  player.setLanguage("it");

  const mp3B64 = Buffer.from("ID3-chunk").toString("base64");
  const now = Date.now();
  player.handleDetailed(
    {
      type: "audio",
      sequence: 1,
      language: "it",
      audio_format: "audio/mpeg",
      sample_rate: 24000,
      audio_b64: mp3B64,
      created_at: new Date(now).toISOString(),
    },
    now
  );

  // User switches language before decode completes
  player.setLanguage("en");
  resolveDecode({ tag: "stale-it", duration: 1.0 });
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(scheduled.length, 0);
});

test("CameraRelayClient honors default and overridden capture options", () => {
  const def = new CameraRelayClient();
  assert.deepEqual(def.options(), {
    width: 640,
    height: 360,
    fps: 15,
    quality: 0.6,
  });

  const custom = new CameraRelayClient({
    width: 1280,
    height: 720,
    fps: 12,
    quality: 0.75,
  });
  assert.deepEqual(custom.options(), {
    width: 1280,
    height: 720,
    fps: 12,
    quality: 0.75,
  });
});
