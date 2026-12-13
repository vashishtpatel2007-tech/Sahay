class SupervisorPCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frame=new Int16Array(480);
    this.position=0;
    this.phase=0;
  }
  process(inputs) {
    const channel=inputs[0]?.[0];
    if (!channel) return true;
    for(let i=0;i<channel.length;i++){
      this.phase+=24000;
      if(this.phase<sampleRate) continue;
      this.phase-=sampleRate;
      const center=Math.max(-1,Math.min(1,channel[i]));
      this.frame[this.position++]=center<0?center*32768:center*32767;
      if(this.position===this.frame.length){
        this.port.postMessage(this.frame.buffer,[this.frame.buffer]);
        this.frame=new Int16Array(480);
        this.position=0;
      }
    }
    return true;
  }
}
registerProcessor("supervisor-pcm",SupervisorPCM);
