import type { TranscriptEntry, TurnLatency } from '../src/types';

export type GPUEvent =
  | { type: 'ready'; call_id: string; tts_model?: string }
  | { type: 'transcript'; entry: TranscriptEntry }
  | { type: 'latency'; entry: TurnLatency }
  | { type: 'state'; state: string }
  | { type: 'error'; message: string }
  | { type: 'ended' }
  | { type: 'flush' | 'audio-start'; generation: number }
  | { type: 'drain'; generation: number; id: string };

export class DirectAudio {
  private readonly context = new AudioContext({ sampleRate: 16000, latencyHint: 'interactive' });
  private readonly playback = new AudioContext({ latencyHint: 'interactive' });
  private stream?: MediaStream;
  private socket?: WebSocket;
  private queue = new Set<AudioBufferSourceNode>();
  private generation = 0;
  private until = 0;
  private closed = false;
  private timeout?: number;

  constructor(private event: (event: GPUEvent) => void) {}

  async start(ticket: string) {
    await Promise.all([this.context.resume(), this.playback.resume()]);
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    if (this.closed) { stream.getTracks().forEach(track => track.stop()); return; }
    this.stream = stream;
    await this.context.audioWorklet.addModule('./microphone.js');
    if (this.closed) return;
    const mic = new AudioWorkletNode(this.context, 'microphone', { numberOfOutputs: 0 });
    this.context.createMediaStreamSource(stream).connect(mic);
    const socket = this.socket = new WebSocket(new URL('./voice', location.href).href.replace(/^https:/, 'wss:'));
    socket.binaryType = 'arraybuffer';
    this.timeout = window.setTimeout(() => this.close('连接超时，请重新进入。'), 40000);
    socket.onopen = () => socket.send(JSON.stringify({ ticket }));
    socket.onclose = () => this.close('连接已断开，请重新进入。');
    socket.onmessage = ({ data }) => {
      if (this.closed) return;
      if (typeof data !== 'string') { this.play(data); return; }
      const event: GPUEvent = JSON.parse(data);
      if (event.type === 'ready') {
        clearTimeout(this.timeout);
        mic.port.onmessage = packet => {
          if (socket.readyState !== WebSocket.OPEN) return;
          if (socket.bufferedAmount > this.context.sampleRate * 2) this.close('上行网络拥堵，请重试。');
          else socket.send(packet.data);
        };
      } else if (event.type === 'flush') {
        this.generation = event.generation;
        this.flush();
      } else if (event.type === 'drain') {
        // 用播放队列末尾的静音标记确认实际播放，暂停和打断后不误提交。
        if (event.generation !== this.generation) return;
        const marker = this.schedule(this.playback.createBuffer(1, 1, this.playback.sampleRate));
        marker.addEventListener('ended', () => {
          if (event.generation === this.generation && socket.readyState === WebSocket.OPEN)
            socket.send(JSON.stringify({ ...event, type: 'played' }));
        });
      } else if (event.type === 'error') return this.close(event.message);
      else if (event.type === 'ended') return this.close();
      this.event(event);
    };
  }

  private play(data: ArrayBuffer) {
    if (data.byteLength <= 4 || new DataView(data).getUint32(0) !== this.generation) return;
    const pcm = new Int16Array(data, 4);
    const buffer = this.playback.createBuffer(1, pcm.length, 24000);
    const samples = buffer.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) samples[i] = pcm[i] / 32768;
    this.schedule(buffer);
  }

  private schedule(buffer: AudioBuffer) {
    const source = this.playback.createBufferSource();
    source.buffer = buffer;
    source.connect(this.playback.destination);
    this.queue.add(source);
    source.onended = () => this.queue.delete(source);
    const at = Math.max(this.playback.currentTime, this.until);
    source.start(at);
    this.until = at + buffer.duration;
    return source;
  }

  private flush() {
    this.queue.forEach(source => source.stop());
    this.queue.clear();
    this.until = 0;
  }

  mute(value: boolean) {
    this.stream?.getAudioTracks().forEach(track => { track.enabled = !value; });
  }

  close(error?: string) {
    if (this.closed) return;
    this.closed = true;
    clearTimeout(this.timeout);
    this.socket?.close();
    this.stream?.getTracks().forEach(track => track.stop());
    this.flush();
    void this.context.close();
    void this.playback.close();
    this.event(error ? { type: 'error', message: error } : { type: 'ended' });
  }
}
