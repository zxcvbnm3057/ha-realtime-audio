class RoseAssistantChatPanel extends HTMLElement {
  connectedCallback() {
    if (this.firstChild) return;
    const frame = document.createElement('iframe');
    frame.src = '/rose_assistant';
    frame.title = 'Rose Assistant';
    frame.allow = 'microphone';
    frame.style.cssText = 'display:block;width:100%;height:100dvh;border:0';
    this.append(frame);
  }
}

if (!customElements.get('rose-assistant-chat-panel')) {
  customElements.define('rose-assistant-chat-panel', RoseAssistantChatPanel);
}
