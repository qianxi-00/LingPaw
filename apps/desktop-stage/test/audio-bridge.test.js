"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { microphoneConstraints, UplinkFramer, PlaybackQueue, AudioBridge } = require("../src/audio-bridge");

function pcm(samples) {
  const bytes = Buffer.alloc(samples.length * 2);
  samples.forEach((sample, index) => bytes.writeInt16LE(sample, index * 2));
  return bytes;
}

test("capture constraints require mono 16 kHz with echo, noise and gain processing", () => {
  assert.deepEqual(microphoneConstraints(), { video: false, audio: {
    sampleRate: 16000, channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true,
  } });
});

test("Float32 uplink emits independent little-endian 20 ms frames across worklet quanta", () => {
  const framer = new UplinkFramer();
  const frames = [];
  const send = frame => frames.push(frame);
  framer.push(new Float32Array(128).fill(1), send);
  framer.push(new Float32Array(128).fill(-1), send);
  assert.equal(frames.length, 0);
  framer.push(new Float32Array(128).fill(0.5), send);
  assert.equal(frames.length, 1);
  assert.equal(frames[0].byteLength, 640);
  const first = Buffer.from(frames[0]);
  assert.equal(first.readInt16LE(0), 32767);
  assert.equal(first.readInt16LE(128 * 2), -32768);
  assert.equal(first.readInt16LE(319 * 2), 16384);
  framer.push(new Float32Array(256).fill(-0.5), send);
  assert.equal(frames.length, 2);
  assert.equal(Buffer.from(frames[1]).readInt16LE(0), 16384);
  assert.equal(Buffer.from(frames[1]).readInt16LE(639 - 1), -16384);
  assert.notEqual(frames[0].buffer, frames[1].buffer);
  assert.deepEqual(Buffer.from(frames[0]), first);
});

test("PCM clipping, silence, incomplete frames and multiple frames have deterministic boundaries", () => {
  const framer = new UplinkFramer();
  const frames = [];
  const input = new Float32Array(320 * 3 + 1);
  input.set([2, -2, 0, NaN, Infinity, -Infinity]);
  framer.push(input, frame => frames.push(Buffer.from(frame)));
  assert.equal(frames.length, 3);
  assert.deepEqual(frames[0].subarray(0, 12), pcm([32767, -32768, 0, 0, 32767, -32768]));
  assert.equal(framer.offset, 2);
});

test("native 24 kHz PCM16 playback and 48 kHz interpolation never reinterpret bytes as floats", () => {
  const queue = new PlaybackQueue(24000);
  queue.enqueue(pcm([-32768, -16384, 0, 16384, 32767]), 24000);
  const output = new Float32Array(7);
  queue.read(output);
  assert.deepEqual([...output], [-1, -0.5, 0, 0.5, 32767 / 32768, 0, 0]);
  assert.equal(queue.size, 0);
  const resampled = new PlaybackQueue(48000);
  resampled.enqueue(pcm([-32768, 0]), 24000);
  const interpolated = new Float32Array(4);
  resampled.read(interpolated);
  assert.deepEqual([...interpolated], [-1, -0.5, 0, 0]);
});

test("bounded playback keeps newest samples, flush is O(1) and no old samples leak after barge-in", () => {
  const queue = new PlaybackQueue(24000, 1);
  queue.enqueue(pcm(Array.from({ length: 48 }, (_, index) => index)), 24000);
  assert.equal(queue.size, 24);
  const latest = new Float32Array(24);
  queue.read(latest);
  assert.deepEqual([...latest], Array.from({ length: 24 }, (_, index) => (index + 24) / 32768));
  queue.enqueue(pcm([1, 2, 3]), 24000);
  const allocation = queue.samples;
  queue.flushPlayback();
  assert.equal(queue.samples, allocation);
  assert.equal(queue.size, 0);
  const silence = new Float32Array(32).fill(1);
  queue.read(silence);
  assert.ok(silence.every(sample => sample === 0));
  queue.enqueue(pcm([-32768]), 24000);
  queue.read(silence);
  assert.equal(silence[0], -1);
  assert.ok(silence.subarray(1).every(sample => sample === 0));
  assert.throws(() => queue.enqueue(Buffer.alloc(1), 24000), /PCM16/);
  assert.throws(() => queue.enqueue(Buffer.alloc(2), 0), /PCM16/);
  assert.throws(() => queue.enqueue(Buffer.alloc(2), 24000.5), /PCM16/);
});

test("flush cost remains below 5 ms for a full queue (measured amortized)", context => {
  const queue = new PlaybackQueue(24000);
  queue.enqueue(Buffer.alloc(48000), 24000);
  const start = process.hrtime.bigint();
  for (let iteration = 0; iteration < 10000; iteration++) queue.flushPlayback();
  const elapsed = Number(process.hrtime.bigint() - start) / 1000000 / 10000;
  context.diagnostic("flushPlayback mean " + elapsed.toFixed(6) + " ms; 24 kHz / 1000 ms bounded capacity");
  assert.ok(elapsed < 5);
});

function fakeAudio() {
  const contexts = [];
  const nodes = [];
  let requested;
  const track = { stops: 0, stop() { this.stops++; } };
  const stream = { getTracks: () => [track] };
  class Context {
    constructor(options) {
      this.options = options;
      this.modules = [];
      this.audioWorklet = { addModule: async url => this.modules.push(url) };
      contexts.push(this);
    }
    async resume() { this.resumed = true; }
    async close() { this.closed = true; }
    createMediaStreamSource(source) {
      assert.equal(source, stream);
      return { connect: target => { this.sourceTarget = target; } };
    }
  }
  class Worklet {
    constructor(context, name, options) {
      Object.assign(this, { context, name, options, messages: [] });
      this.port = { postMessage: message => this.messages.push(message) };
      nodes.push(this);
    }
    connect() { this.connected = true; }
    disconnect() { this.disconnected = true; }
  }
  const mediaDevices = { async getUserMedia(constraints) { requested = constraints; return stream; } };
  return { contexts, nodes, track, stream, Context, Worklet, mediaDevices, constraints: () => requested };
}

test("injectable audio bridge wires 16 kHz capture, native 24 kHz playback and immediate flush", async () => {
  const fake = fakeAudio();
  const uplink = [];
  const bridge = new AudioBridge({ ...fake, onUplink: (...args) => uplink.push(args) });
  assert.equal(await bridge.start(), true);
  assert.deepEqual(fake.constraints(), microphoneConstraints());
  assert.deepEqual(fake.contexts.map(context => context.options.sampleRate), [16000, 24000]);
  assert.ok(fake.contexts.every(context => context.resumed));
  assert.ok(fake.contexts.every(context => context.modules.includes("./audio-bridge.js")));
  const [capture, playback] = fake.nodes;
  const bytes = new Uint8Array(640);
  capture.port.onmessage({ data: bytes });
  assert.deepEqual(uplink, [[bytes, 16000]]);
  bridge.play(bytes, 24000);
  bridge.flushPlayback();
  assert.deepEqual(playback.messages, [{ pcm: bytes, sampleRateHz: 24000 }, { flush: true }]);
  assert.equal(await bridge.start(), false);
  bridge.stop();
  bridge.stop();
  capture.port.onmessage({ data: bytes });
  assert.equal(uplink.length, 1);
  assert.equal(fake.track.stops, 1);
  assert.ok(fake.contexts.every(context => context.closed));
  assert.ok(fake.nodes.every(node => node.disconnected));
});

test("mic disable while permission is pending releases the late stream, never creating contexts", async () => {
  const fake = fakeAudio();
  let deliver;
  fake.mediaDevices.getUserMedia = () => new Promise(resolve => { deliver = resolve; });
  const bridge = new AudioBridge({ ...fake, onUplink() {} });
  const pending = bridge.start();
  bridge.stop();
  deliver(fake.stream);
  assert.equal(await pending, false);
  assert.equal(fake.track.stops, 1);
  assert.equal(fake.contexts.length, 0);
});

test("mic failure returns to off and audio context failure releases the acquired track", async () => {
  const fake = fakeAudio();
  const bridge = new AudioBridge({ ...fake, onUplink() {}, Context: class { constructor() { throw new Error("no audio device"); } } });
  await assert.rejects(() => bridge.start(), /no audio device/);
  assert.equal(bridge.session, null);
  assert.equal(fake.track.stops, 1);
});

test("AudioWorklet processors execute capture, 24 kHz playback and barge-in flush without microphone", () => {
  const registered = new Map();
  const frames = [];
  const context = {
    Float32Array, Uint8Array, ArrayBuffer, DataView, sampleRate: 24000,
    AudioWorkletProcessor: class { constructor() { this.port = { postMessage: frame => frames.push(frame) }; } },
    registerProcessor: (name, processor) => registered.set(name, processor),
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/audio-bridge.js"), "utf8"), context);
  const Capture = registered.get("lingpaw-capture");
  const capture = new Capture();
  capture.process([[new Float32Array(320).fill(1)]]);
  assert.equal(frames[0].byteLength, 640);
  const Playback = registered.get("lingpaw-playback");
  const playback = new Playback();
  playback.port.onmessage({ data: { pcm: new Uint8Array(pcm([-32768, 16384])), sampleRateHz: 24000 } });
  const output = new Float32Array(4);
  assert.equal(playback.process([], [[output]]), true);
  assert.deepEqual([...output], [-1, 0.5, 0, 0]);
  playback.port.onmessage({ data: { pcm: new Uint8Array(pcm([32767])), sampleRateHz: 24000 } });
  playback.port.onmessage({ data: { flush: true } });
  playback.process([], [[output]]);
  assert.ok(output.every(sample => sample === 0));
});
