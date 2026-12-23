"use strict";

const UPLINK_RATE = 16000;
const DOWNLINK_RATE = 24000;
const FRAME_SAMPLES = UPLINK_RATE / 50;

function microphoneConstraints() {
  return {
    audio: {
      echoCancellation: true, noiseSuppression: true, autoGainControl: true,
      sampleRate: UPLINK_RATE, channelCount: 1,
    },
    video: false,
  };
}

class UplinkFramer {
  constructor() {
    this.frame = new DataView(new ArrayBuffer(FRAME_SAMPLES * 2));
    this.offset = 0;
  }

  push(samples, send) {
    for (const sample of samples) {
      const clipped = Math.max(-1, Math.min(1, sample));
      this.frame.setInt16(this.offset, Math.round(clipped * (clipped < 0 ? 32768 : 32767)), true);
      this.offset += 2;
      if (this.offset === FRAME_SAMPLES * 2) {
        send(new Uint8Array(this.frame.buffer));
        this.frame = new DataView(new ArrayBuffer(FRAME_SAMPLES * 2));
        this.offset = 0;
      }
    }
  }
}

class PlaybackQueue {
  constructor(outputRate = DOWNLINK_RATE, maxMs = 1000) {
    this.rate = outputRate;
    this.samples = new Float32Array(Math.ceil(outputRate * maxMs / 1000));
    this.flushPlayback();
  }

  enqueue(pcm, sampleRateHz) {
    if (!(pcm instanceof Uint8Array) || pcm.byteLength % 2 || !Number.isInteger(sampleRateHz) ||
        sampleRateHz < 8000 || sampleRateHz > 192000) throw new RangeError("Invalid PCM16 input");
    const view = new DataView(pcm.buffer, pcm.byteOffset, pcm.byteLength);
    const inputLength = pcm.byteLength / 2;
    const ratio = sampleRateHz / this.rate;
    const length = Math.round(inputLength / ratio);
    const capacity = this.samples.length;
    for (let index = Math.max(0, length - capacity); index < length; index++) {
      const position = index * ratio;
      const start = Math.floor(position);
      const first = view.getInt16(start * 2, true);
      const second = view.getInt16(Math.min(start + 1, inputLength - 1) * 2, true);
      this.samples[this.writeIndex] = (first + (second - first) * (position - start)) / 32768;
      this.writeIndex = (this.writeIndex + 1) % capacity;
    }
    this.size = Math.min(capacity, this.size + length);
  }

  read(output) {
    const count = Math.min(this.size, output.length);
    const capacity = this.samples.length;
    const start = this.writeIndex - this.size + capacity;
    for (let index = 0; index < count; index++) output[index] = this.samples[(start + index) % capacity];
    output.fill(0, count);
    this.size -= count;
  }

  flushPlayback() {
    this.writeIndex = 0;
    this.size = 0;
  }
}

if (typeof registerProcessor === "function") {
  class CaptureProcessor extends AudioWorkletProcessor {
    constructor() {
      super();
      this.framer = new UplinkFramer();
    }

    process(inputs) {
      const samples = inputs[0]?.[0];
      if (samples) this.framer.push(samples, frame => this.port.postMessage(frame, [frame.buffer]));
      return true;
    }
  }

  class PlaybackProcessor extends AudioWorkletProcessor {
    constructor() {
      super();
      this.queue = new PlaybackQueue(sampleRate);
      this.port.onmessage = ({ data }) => {
        if (data.flush) this.queue.flushPlayback();
        else this.queue.enqueue(data.pcm, data.sampleRateHz);
      };
    }

    process(_inputs, outputs) {
      const output = outputs[0]?.[0];
      if (output) this.queue.read(output);
      return true;
    }
  }

  registerProcessor("lingpaw-capture", CaptureProcessor);
  registerProcessor("lingpaw-playback", PlaybackProcessor);
}

class AudioBridge {
  constructor({ onUplink, mediaDevices = navigator.mediaDevices, Context = AudioContext, Worklet = AudioWorkletNode }) {
    this.onUplink = onUplink;
    this.mediaDevices = mediaDevices;
    this.Context = Context;
    this.Worklet = Worklet;
  }

  async start() {
    if (this.session) return false;
    const session = {};
    this.session = session;
    try {
      const stream = await this.mediaDevices.getUserMedia(microphoneConstraints());
      if (session !== this.session) {
        for (const track of stream.getTracks()) track.stop();
        return false;
      }
      session.stream = stream;
      session.input = new this.Context({ sampleRate: UPLINK_RATE, latencyHint: "interactive" });
      session.output = new this.Context({ sampleRate: DOWNLINK_RATE, latencyHint: "interactive" });
      await Promise.all([session.input, session.output].map(async context => {
        await context.audioWorklet.addModule("./audio-bridge.js");
        await context.resume();
      }));
      if (session !== this.session) return false;
      session.capture = new this.Worklet(session.input, "lingpaw-capture", { channelCount: 1, numberOfOutputs: 0 });
      session.capture.port.onmessage = ({ data }) => {
        if (this.session === session) this.onUplink(data, UPLINK_RATE);
      };
      session.input.createMediaStreamSource(stream).connect(session.capture);
      session.playback = new this.Worklet(session.output, "lingpaw-playback", {
        numberOfInputs: 0, outputChannelCount: [1],
      });
      session.playback.connect(session.output.destination);
      return true;
    } catch (error) {
      if (this.session === session) this.stop();
      throw error;
    }
  }

  play(pcm, sampleRateHz) {
    this.session?.playback?.port.postMessage({ pcm, sampleRateHz });
  }

  flushPlayback() {
    this.session?.playback?.port.postMessage({ flush: true });
  }

  stop() {
    const session = this.session;
    if (!session) return;
    this.flushPlayback();
    this.session = null;
    for (const track of session.stream?.getTracks() ?? []) track.stop();
    session.capture?.disconnect();
    session.playback?.disconnect();
    session.input?.close();
    session.output?.close();
  }
}

if (typeof module !== "undefined") {
  module.exports = { microphoneConstraints, UplinkFramer, PlaybackQueue, AudioBridge };
}
