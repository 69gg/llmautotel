// 按模型的输入采样率采集，每 20 ms 交付一次单声道 PCM16。
class Microphone extends AudioWorkletProcessor {
  samples = new Int16Array(sampleRate / 50);
  offset = 0;

  process(inputs) {
    const mono = inputs[0]?.[0];
    if (!mono) return true;
    for (const value of mono) {
      this.samples[this.offset++] = Math.max(-32768, Math.min(32767, value * 32768));
      if (this.offset === this.samples.length) {
        this.port.postMessage(this.samples.buffer);
        this.offset = 0;
      }
    }
    return true;
  }
}
registerProcessor('microphone', Microphone);
