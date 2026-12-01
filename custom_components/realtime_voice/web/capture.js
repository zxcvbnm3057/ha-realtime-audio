class Capture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.port.onmessage = ({ data }) => {
      this.port.postMessage(null);
      this.recording = data;
    };
  }

  process(inputs) {
    const channels = inputs[0];
    if (!this.recording || !channels.length) return true;
    const buffer = new ArrayBuffer(channels[0].length * 2);
    const pcm = new DataView(buffer);
    for (let i = 0; i < channels[0].length; i++) {
      const sample = channels.reduce((sum, channel) => sum + channel[i], 0) / channels.length;
      pcm.setInt16(i * 2, Math.round(Math.max(-1, Math.min(1, sample)) * 32767), true);
    }
    this.port.postMessage(buffer, [buffer]);
    return true;
  }
}

registerProcessor('realtime-capture', Capture);
