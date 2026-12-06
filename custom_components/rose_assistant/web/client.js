const get = (id) => document.getElementById(id);
const status = get('status');
const speak = get('speak');
const connect = get('connect');
const stop = get('stop');
const provider = get('provider');
const refreshModels = get('refresh-models');
const mode = get('mode');
const promptEditor = get('prompt-editor');
const prompt = get('prompt');
const turnMode = get('turn-mode');
const openingDelay = get('opening-delay');
const playbackIdle = get('playback-idle');
const loadPrompt = get('load-prompt');
const savePrompt = get('save-prompt');
const promptStatus = get('prompt-status');
let current;
let models = [];

async function loadInstructions() {
  const modelId = provider.value;
  if (!modelId) return;
  savePrompt.disabled = true;
  prompt.disabled = loadPrompt.disabled = true;
  promptStatus.textContent = '正在读取';
  try {
    const response = await fetch(`/api/rose_assistant/models/${encodeURIComponent(modelId)}/instructions`);
    if (!response.ok) throw new Error(`HA HTTP ${response.status}`);
    const settings = await response.json();
    if (provider.value !== modelId) return;
    prompt.value = settings.instructions;
    turnMode.querySelector('[value="smart_turn_v2"]').disabled = models.find(model => model.id === modelId)?.provider !== 'qwen';
    turnMode.value = settings.turn_mode;
    openingDelay.value = settings.opening_delay_ms;
    playbackIdle.value = settings.playback_idle_ms;
    promptEditor.hidden = false;
    savePrompt.disabled = false;
    promptStatus.textContent = '';
  } catch (error) {
    if (provider.value !== modelId) return;
    promptEditor.hidden = true;
    promptStatus.textContent = error.message;
  } finally {
    if (provider.value === modelId) prompt.disabled = loadPrompt.disabled = false;
  }
}

async function saveInstructions() {
  const modelId = provider.value;
  if (!modelId || !openingDelay.reportValidity() || !playbackIdle.reportValidity()) return;
  savePrompt.disabled = true;
  promptStatus.textContent = '正在保存';
  try {
    const response = await fetch(`/api/rose_assistant/models/${encodeURIComponent(modelId)}/instructions`, {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({instructions: prompt.value, turn_mode: turnMode.value,
        opening_delay_ms: openingDelay.valueAsNumber, playback_idle_ms: playbackIdle.valueAsNumber}),
    });
    if (!response.ok) throw new Error(`HA HTTP ${response.status}`);
    if (provider.value === modelId) promptStatus.textContent = '已保存，请重新连接以使用新设置';
  } catch (error) {
    if (provider.value === modelId) promptStatus.textContent = error.message;
  } finally {
    if (provider.value === modelId) savePrompt.disabled = false;
  }
}

function updateManualButton(state) {
  if (current !== state || state.mode !== 'manual') return;
  speak.disabled = state.awaitingReply;
}

function captions(state, event) {
  if (event.type === 'user_text_discard') {
    state.inputs.get(event.item_id)?.remove();
    state.inputs.delete(event.item_id);
    state.earlyText.delete(event.item_id);
    state.committedInputs.delete(event.item_id);
  } else if (event.type === 'user_text_partial') {
    if (state.earlyText.has(event.item_id)) return;
    let line = state.inputs.get(event.item_id);
    if (!line) {
      line = document.createTextNode('');
      get('transcript').append(line);
      state.inputs.set(event.item_id, line);
    }
    line.textContent = `你：${event.text || '…'}\n`;
  } else if (event.type === 'user_text') {
    const line = state.inputs.get(event.item_id);
    if (line) {
      line.textContent = `你：${event.text || '（转写不可用）'}\n`;
      if (state.committedInputs.delete(event.item_id)) state.inputs.delete(event.item_id);
      else state.earlyText.set(event.item_id, event.text);
    } else {
      state.earlyText.set(event.item_id, event.text);
    }
  } else if (event.type === 'input_committed') {
    state.committedInputs.add(event.item_id);
    const existing = state.inputs.get(event.item_id);
    const line = existing || document.createTextNode('你：…\n');
    if (!existing) get('transcript').append(line);
    if (state.earlyText.has(event.item_id)) {
      line.textContent = `你：${state.earlyText.get(event.item_id) || '（转写不可用）'}\n`;
      state.earlyText.delete(event.item_id);
      state.inputs.delete(event.item_id);
      state.committedInputs.delete(event.item_id);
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

async function voiceStatus() {
  const response = await fetch('/api/rose_assistant/status');
  if (response.status === 503) throw new Error('请先启用 Rose Assistant 的语音聊天开关');
  if (!response.ok) throw new Error(`HA HTTP ${response.status}`);
  return response.json();
}

function showMcpStatus(servers) {
  const lines = servers.map(server => {
    const line = document.createElement('li');
    const labels = {
      disabled: '调用开关未开启',
      failed: `工具发现失败（${server.reason}）`,
      missing_tools: `只找到 ${server.loaded}/${server.expected} 个已勾选的工具`,
      ready: `已加载 ${server.loaded} 个工具`,
    };
    line.textContent = `${server.name}：${labels[server.status]}`;
    return line;
  });
  if (!lines.length) {
    const line = document.createElement('li');
    line.textContent = '当前语音模型未配置 MCP 服务';
    lines.push(line);
  }
  get('mcp-status').replaceChildren(...lines);
}

async function loadModels() {
  refreshModels.disabled = connect.disabled = true;
  const selected = provider.value;
  try {
    ({ models } = await voiceStatus());
    provider.replaceChildren(...models.map(model => new Option(model.title, model.id)));
    if (models.some(model => model.id === selected)) provider.value = selected;
    status.textContent = '';
    await loadInstructions();
  } catch (error) {
    provider.replaceChildren();
    status.textContent = error.message;
  } finally {
    refreshModels.disabled = false;
    connect.disabled = !provider.value;
  }
}

function clearAudio(state) {
  clearTimeout(state.finishTimer);
  state.finishTimer = undefined;
  state.pendingPlayback = undefined;
  for (const source of state.playing) source.stop();
  state.playing.clear();
  state.nextTime = 0;
}

function disconnect(state, message) {
  if (!state || current !== state) return;
  current = undefined;
  clearTimeout(state.finishTimer);
  clearAudio(state);
  state.ws?.close();
  state.stream?.getTracks().forEach((track) => track.stop());
  state.context?.close();
  speak.disabled = stop.disabled = true;
  mode.disabled = provider.disabled = refreshModels.disabled = false;
  connect.disabled = !provider.value;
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
  source.onended = () => {
    state.playing.delete(source);
    finishPlayback(state);
  };
  const time = Math.max(state.nextTime, state.context.currentTime + 0.02);
  state.audioItem?.chunks.push({ start: time, duration: buffer.duration });
  source.start(time);
  state.nextTime = time + buffer.duration;
}

function finishPlayback(state) {
  const pending = state.pendingPlayback;
  if (current !== state || !pending || state.playing.size || state.finishTimer !== undefined) return;
  const timestamp = state.context.getOutputTimestamp?.();
  const audibleTime = timestamp?.contextTime;
  const delay = audibleTime > 0
    ? Math.max(0, state.nextTime - audibleTime)
    : (state.context.baseLatency || 0) + (state.context.outputLatency || 0);
  state.finishTimer = setTimeout(() => {
    state.finishTimer = undefined;
    if (current === state && state.pendingPlayback === pending && state.ws.readyState === WebSocket.OPEN) {
      state.pendingPlayback = undefined;
      state.ws.send(JSON.stringify({ type: 'playback_finished', ...pending }));
    }
  }, delay * 1000);
}

connect.onclick = async () => {
  const state = {
    mode: mode.value, playing: new Set(), nextTime: 0,
    inputs: new Map(), committedInputs: new Set(), earlyText: new Map(), replies: new Map(), awaitingReply: false,
  };
  current = state;
  mode.disabled = provider.disabled = refreshModels.disabled = connect.disabled = true;
  get('transcript').textContent = '';
  get('tools').textContent = '';
  get('mcp-status').replaceChildren();
  status.textContent = '正在连接';
  try {
    if (!window.isSecureContext) {
      throw new Error('麦克风需要安全连接，请用 HTTPS 打开 Home Assistant');
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error('当前浏览器或内嵌页面无法访问麦克风，请用系统浏览器打开语音页');
    }
    state.context = new AudioContext();
    await state.context.resume();
    state.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: { exact: true } },
    });
    if (state.stream.getAudioTracks()[0]?.getSettings().echoCancellation !== true) {
      throw new Error('浏览器未启用麦克风回声消除');
    }
    await state.context.audioWorklet.addModule('/rose_assistant/capture.js');
    state.capture = new AudioWorkletNode(state.context, 'realtime-capture', { numberOfOutputs: 0 });
    state.context.createMediaStreamSource(state.stream).connect(state.capture);
    const { url, models } = await voiceStatus();
    const model = models.find(item => item.id === provider.value);
    if (!model) throw new Error('所选模型不可用，请刷新模型列表');
    const address = new URL(url, location.href);
    address.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = state.ws = new WebSocket(address);
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => ws.send(JSON.stringify({
      type: 'start', model_id: model.id, format: 'pcm_s16le',
      input_rate: state.context.sampleRate,
      mode: state.mode === 'manual' ? 'manual' : 'auto', playback_ack: true,
    }));
    ws.onclose = () => disconnect(state, state.closeMessage || '连接已关闭');
    ws.onerror = () => disconnect(state, 'WebSocket 连接失败');
    state.capture.port.onmessage = ({ data }) => {
      if (current !== state || state.ending || ws.readyState !== WebSocket.OPEN) return;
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
        get('tools').textContent = (event.tools || []).join(', ');
        if (event.mcp_status) showMcpStatus(event.mcp_status);
        if (state.mode === 'manual') {
          updateManualButton(state);
          status.textContent = '已连接';
        } else {
          state.capture.port.postMessage(true);
          status.textContent = '已连接 · 自动轮次';
        }
      } else if (event.type === 'tool_result') {
        get('transcript').append(`工具：${event.name} · ${event.ok ? '成功' : '失败'}\n`);
      } else if (event.type === 'session_ending' || event.type === 'session_ended') {
        state.ending = true;
        state.capture.port.postMessage(false);
        state.stream.getTracks().forEach(track => track.stop());
        speak.disabled = true;
        status.textContent = '正在结束对话';
        if (event.type === 'session_ended') {
          clearTimeout(state.finishTimer);
          state.finishTimer = undefined;
          state.pendingPlayback = {};
          state.closeMessage = '对话已结束';
          finishPlayback(state);
        }
      } else if (event.type === 'audio_item') {
        state.audioItem = { id: event.item_id, index: event.content_index, chunks: [] };
      } else if (event.type === 'clear_audio') {
        const item = state.audioItem;
        const outputTime = state.context.getOutputTimestamp?.().contextTime ?? state.context.currentTime;
        clearAudio(state);
        state.audioItem = undefined;
        if (item && item.id === event.item_id && item.index === event.content_index) {
          const seconds = item.chunks.reduce((sum, chunk) =>
            sum + Math.max(0, Math.min(chunk.duration, outputTime - chunk.start)), 0);
          ws.send(JSON.stringify({ type: 'playback_interrupted', item_id: item.id,
            content_index: item.index, audio_end_ms: Math.min(event.duration_ms, Math.floor(seconds * 1000)) }));
        }
      } else if (event.type === 'error' && event.code === 'model_reply_timeout') {
        speak.disabled = true;
        state.closeMessage = '模型回复超时，会话已结束';
      } else if (event.type === 'session_idle') {
        state.closeMessage = '播放后未检测到新的对话轮次，会话已结束';
      } else if (event.type === 'turn_done' || event.type === 'error') {
        if (event.playback_ack) {
          clearTimeout(state.finishTimer);
          state.finishTimer = undefined;
          state.pendingPlayback = { response_id: event.response_id };
          finishPlayback(state);
        }
        state.awaitingReply = false;
        updateManualButton(state);
        status.textContent = event.code || '回复已生成';
      }
    };
    stop.disabled = false;
  } catch (error) {
    const message = error.constraint === 'echoCancellation'
      ? '当前浏览器或麦克风无法启用回声消除'
      : error.name === 'NotAllowedError'
        ? '无法访问麦克风，请检查浏览器的站点权限；使用侧边栏时也可直接打开 /rose_assistant'
        : error.message;
    disconnect(state, message);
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
refreshModels.onclick = loadModels;
loadPrompt.onclick = loadInstructions;
savePrompt.onclick = saveInstructions;
loadModels();
