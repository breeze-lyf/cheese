class PcmTap extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch && ch.length) {
      this.port.postMessage(ch);
    }
    return true;
  }
}
registerProcessor("pcm-tap", PcmTap);
