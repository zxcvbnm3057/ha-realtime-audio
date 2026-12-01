class RealtimeVoiceChatPanel extends HTMLElement {
  connectedCallback() {
    if (this.firstChild) return;
    const frame = document.createElement('iframe');
    frame.src = '/realtime_voice';
    frame.title = 'Realtime Voice';
    frame.allow = 'microphone';
    frame.style.cssText = 'display:block;width:100%;height:100dvh;border:0';
    this.append(frame);
  }
}

if (!customElements.get('realtime-voice-chat-panel')) {
  customElements.define('realtime-voice-chat-panel', RealtimeVoiceChatPanel);
}
