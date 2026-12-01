const get = (id) => document.getElementById(id);
const status = get('status');
const speak = get('speak');
const connect = get('connect');
const stop = get('stop');
const provider = get('provider');
const mode = get('mode');
const token = get('token');
const load = get('load');
let current;

function updateManualButton(state) {
  if (current !== state || state.mode !== 'manual') return;
  speak.disabled = state.awaitingReply;
}

function captions(state, event) {
  if (event.type === 'user_text') {
    const line = state.inputs.get(event.item_id);
    if (line) {
      line.textContent = `你：${event.text || '（转写不可用）'}\n`;
      state.inputs.delete(event.item_id);
    } else {
      state.earlyText.set(event.item_id, event.text);
    }
  } else if (event.type === 'input_committed') {
    const line = document.createTextNode('你：…\n');
    get('transcript').append(line);
    if (state.earlyText.has(event.item_id)) {
      line.textContent = `你：${state.earlyText.get(event.item_id) || '（转写不可用）'}\n`;
      state.earlyText.delete(event.item_id);
    } else {
      state.inputs.set(event.item_id, line);
    }
  } else if (event.type === 'assistant_text') {
    let line = state.replies.get(event.response_id);
    if (!line) {
      line = document.createTextNode('助手：');
      get('transcript').append(line, '\n');
      state.replies.set(event.response_id, line);
    }
    line.textContent += event.text;
  } else if (event.type === 'turn_done' || event.type === 'response_done') {
    state.replies.delete(event.response_id);
  }
}

async function ticket() {
  const response = await fetch('/api/realtime_voice/ticket', {
    method: 'POST', headers: { Authorization: `Bearer ${token.value.trim()}` },
  });
  if (response.status === 503) throw new Error('请先添加并启用 Realtime Voice 集成');
  if (!response.ok) throw new Error(`HA HTTP ${response.status}`);
  return response.json();
}

load.onclick = async () => {
  try {
    const { providers } = await ticket();
    provider.textContent = providers[0];
    connect.disabled = false;
    status.textContent = '请选择对话模式并连接';
  } catch (error) {
    status.textContent = error.message;
  }
};

function clearAudio(state) {
  for (const source of state.playing) source.stop();
  state.playing.clear();
  state.nextTime = 0;
}

function disconnect(state, message) {
  if (!state || current !== state) return;
  current = undefined;
  clearAudio(state);
  state.ws?.close();
  state.stream?.getTracks().forEach((track) => track.stop());
  state.context?.close();
  speak.disabled = stop.disabled = true;
  mode.disabled = load.disabled = connect.disabled = false;
  speak.textContent = '开始说话';
  status.textContent = message;
}

function play(state, data) {
  const pcm = new DataView(data);
  const buffer = state.context.createBuffer(1, data.byteLength / 2, state.outputRate);
  const samples = buffer.getChannelData(0);
  for (let i = 0; i < samples.length; i++) samples[i] = pcm.getInt16(i * 2, true) / 32768;
  const source = state.context.createBufferSource();
  source.buffer = buffer;
  source.connect(state.context.destination);
  state.playing.add(source);
  source.onended = () => state.playing.delete(source);
  const time = Math.max(state.nextTime, state.context.currentTime + 0.02);
  source.start(time);
  state.nextTime = time + buffer.duration;
}

connect.onclick = async () => {
  const state = {
    mode: mode.value, playing: new Set(), nextTime: 0,
    inputs: new Map(), earlyText: new Map(), replies: new Map(), awaitingReply: false,
  };
  current = state;
  mode.disabled = load.disabled = connect.disabled = true;
  get('transcript').textContent = '';
  status.textContent = '正在连接';
  try {
    state.context = new AudioContext();
    await state.context.resume();
    state.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: { exact: true } },
    });
    if (state.stream.getAudioTracks()[0]?.getSettings().echoCancellation !== true) {
      throw new Error('浏览器未启用麦克风回声消除');
    }
    await state.context.audioWorklet.addModule('/realtime_voice/capture.js');
    state.capture = new AudioWorkletNode(state.context, 'realtime-capture', { numberOfOutputs: 0 });
    state.context.createMediaStreamSource(state.stream).connect(state.capture);
    const { url, providers: [activeProvider] } = await ticket();
    provider.textContent = activeProvider;
    token.value = '';
    const address = new URL(url, location.href);
    address.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = state.ws = new WebSocket(address);
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => ws.send(JSON.stringify({
      type: 'start', provider: activeProvider, format: 'pcm_s16le',
      input_rate: state.context.sampleRate,
      mode: state.mode === 'manual' ? 'manual' : activeProvider === 'qwen' ? 'smart_turn_v2' : 'vad',
    }));
    ws.onclose = () => disconnect(state, state.closeMessage || '连接已关闭');
    ws.onerror = () => disconnect(state, 'WebSocket 连接失败');
    state.capture.port.onmessage = ({ data }) => {
      if (current !== state || ws.readyState !== WebSocket.OPEN) return;
      if (data === null) {
        if (state.commitPending) {
          state.commitPending = false;
          ws.send(JSON.stringify({ type: 'commit' }));
        }
      } else if (ws.bufferedAmount > 256 * 1024) {
        disconnect(state, '上传速度不足');
      } else {
        ws.send(data);
      }
    };
    ws.onmessage = ({ data }) => {
      if (current !== state) return;
      if (data instanceof ArrayBuffer) return play(state, data);
      const event = JSON.parse(data);
      captions(state, event);
      if (event.type === 'ready') {
        state.outputRate = event.output_rate;
        if (state.mode === 'manual') {
          updateManualButton(state);
          status.textContent = '已连接';
        } else {
          state.capture.port.postMessage(true);
          status.textContent = '已连接 · 自动轮次';
        }
      } else if (event.type === 'clear_audio') {
        clearAudio(state);
      } else if (event.type === 'error' && event.code === 'model_reply_timeout') {
        speak.disabled = true;
        state.closeMessage = '模型回复超时，会话已结束';
      } else if (event.type === 'turn_done' || event.type === 'error') {
        state.awaitingReply = false;
        updateManualButton(state);
        status.textContent = event.code || '回复已生成';
      }
    };
    stop.disabled = false;
  } catch (error) {
    disconnect(state, error.constraint === 'echoCancellation'
      ? '当前浏览器或麦克风无法启用回声消除'
      : error.message);
  }
};

speak.onclick = () => {
  const state = current;
  if (!state || state.mode !== 'manual') return;
  if (state.recording) {
    state.commitPending = true;
    state.awaitingReply = true;
    speak.disabled = true;
    speak.textContent = '开始说话';
    status.textContent = '等待回复';
  } else {
    speak.textContent = '结束说话';
    status.textContent = '录音中';
  }
  state.recording = !state.recording;
  state.capture.port.postMessage(state.recording);
};

stop.onclick = () => disconnect(current, '已断开');
