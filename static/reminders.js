(() => {
  const root = document.querySelector('[data-reminders]');
  if (!root) return;
  const user = root.dataset.user;
  const key = `desk-reminders:${user}:`;
  const tab = crypto.randomUUID();
  const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel(key + 'updates') : null;
  const drawer = root.querySelector('[data-reminder-drawer]');
  const bell = root.querySelector('[data-reminder-button]');
  const status = root.querySelector('[data-reminder-status]');
  const soundButton = root.querySelector('[data-reminder-sound]');
  const soundStatus = root.querySelector('[data-reminder-sound-status]');
  const volume = root.querySelector('[data-reminder-volume]');
  const list = root.querySelector('[data-reminder-items]');
  const more = root.querySelector('[data-reminder-more]');
  let prefs = {sound_enabled: false, volume: 50};
  let audio, feed, cursor = null, nextBefore = null, itemsSignature = '';
  let nextPoll = 0, inFlight = false, stopped = false, failures = 0;
  let isLeader = false;
  let preferenceWrites = Promise.resolve(), pendingPreferences = 0;
  const memory = new Map();
  const storageGet = name => {
    try { return JSON.parse(localStorage.getItem(key + name) || 'null'); } catch (_) { return memory.get(name) || null; }
  };
  const storageSet = (name, value) => {
    memory.set(name, value);
    try { localStorage.setItem(key + name, JSON.stringify(value)); } catch (_) { /* 单标签页仍正常工作。 */ }
  };
  const lock = async (name, action) => {
    if (navigator.locks) return navigator.locks.request(key + name, {ifAvailable: true}, item => item ? action() : undefined);
    const held = storageGet('lock-' + name);
    if (held && held.until > Date.now()) return;
    storageSet('lock-' + name, {tab, until: Date.now() + 15000});
    await new Promise(resolve => setTimeout(resolve, 80));
    if (storageGet('lock-' + name)?.tab !== tab) return;
    try { return await action(); } finally { storageSet('lock-' + name, null); }
  };
  const send = data => channel?.postMessage(data);
  const soundState = () => {
    const ready = audio?.state === 'running';
    soundButton.textContent = prefs.sound_enabled && ready ? '静音' : '开启声音提醒';
    soundButton.setAttribute('aria-pressed', String(prefs.sound_enabled && ready));
    soundStatus.textContent = !prefs.sound_enabled ? '声音未开启' : ready
      ? (prefs.volume ? '声音已开启 · 叮咚提示' : '音量为零') : '声音尚未启用，请点击开启';
  };
  const prepareAudio = async () => {
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) { soundStatus.textContent = '当前浏览器不支持提示音'; return false; }
    if (!audio) {
      audio = new Audio();
      audio.addEventListener('statechange', soundState);
    }
    try { await audio.resume(); } catch (_) { /* 浏览器禁止播放时显示启用入口。 */ }
    soundState();
    return audio.state === 'running';
  };
  const chime = () => {
    if (!prefs.sound_enabled || audio?.state !== 'running' || !prefs.volume) return false;
    [880, 660].forEach((frequency, index) => {
      const oscillator = audio.createOscillator();
      const gain = audio.createGain();
      const start = audio.currentTime + index * .25;
      oscillator.type = 'sine'; oscillator.frequency.value = frequency;
      gain.gain.setValueAtTime(0, start);
      gain.gain.linearRampToValueAtTime(prefs.volume / 100 * .14, start + .02);
      gain.gain.exponentialRampToValueAtTime(.0001, start + .42);
      oscillator.connect(gain); gain.connect(audio.destination);
      oscillator.start(start); oscillator.stop(start + .45);
    });
    return true;
  };
  const playOnce = async id => {
    if (!prefs.sound_enabled || audio?.state !== 'running') return;
    await lock('sound', () => {
      const previous = storageGet('sound');
      if (previous && (previous.id >= id || Date.now() - previous.at < 5000)) return;
      if (chime()) storageSet('sound', {id, at: Date.now()});
    });
  };
  const request = async (url, data) => {
    const response = await fetch(url, {method: data ? 'POST' : 'GET', credentials: 'same-origin',
      cache: 'no-store', signal: AbortSignal.timeout(10000),
      headers: data ? {'Content-Type': 'application/json', 'X-CSRFToken': root.dataset.csrf} : {},
      ...(data ? {body: JSON.stringify(data)} : {})});
    if (response.redirected || response.status === 401 || response.status === 403) {
      stopped = true; throw new Error('登录或权限已变化，请刷新后重新登录');
    }
    if (!response.ok || !(response.headers.get('content-type') || '').includes('application/json')) throw new Error('消息连接暂时中断，正在重试');
    return response.json();
  };
  const savePreferences = data => {
    pendingPreferences++;
    preferenceWrites = preferenceWrites.catch(() => {}).then(() => request(root.dataset.preferences, data));
    return preferenceWrites.finally(() => pendingPreferences--);
  };
  const openItem = (event, item) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return;
    const dialog = document.getElementById('complaint-dialog');
    if (!dialog) return;
    if (dialog.open) {
      const draft = dialog.querySelector('iframe')?.contentDocument?.querySelector('textarea[name="content"]');
      if (draft?.value.trim() && !confirm('当前回复尚未发送，是否切换投诉？')) { event.preventDefault(); return; }
    }
    event.preventDefault();
    if (drawer.open) drawer.close();
    document.dispatchEvent(new CustomEvent('desk:open-complaint', {detail: {url: item.detail_url, opener: event.currentTarget}}));
  };
  const itemLink = item => {
    const link = document.createElement('a');
    link.href = item.url; link.className = 'reminder-item'; link.dataset.reminderId = item.id;
    const heading = document.createElement('b'); heading.textContent = item.merchant;
    const meta = document.createElement('span'); meta.className = 'reminder-meta'; meta.textContent = `${item.kind} · ${item.time}`;
    const summary = document.createElement('p'); summary.textContent = item.summary;
    const action = document.createElement('small'); action.textContent = '查看处理 →';
    link.append(heading, meta, summary, action);
    link.addEventListener('click', event => openItem(event, item));
    return link;
  };
  const paint = data => {
    feed = data;
    if (String(data.user_id) !== user) { stopped = true; status.textContent = '登录账号已变化，请刷新页面'; return; }
    if (!pendingPreferences) prefs = data.preferences;
    if (document.activeElement !== volume) volume.value = prefs.volume;
    soundState();
    const count = root.querySelector('[data-reminder-count]');
    count.hidden = !data.count; count.textContent = data.count > 99 ? '99+' : data.count;
    root.querySelector('[data-reminder-total]').textContent = data.count;
    bell.setAttribute('aria-label', `消息提醒，${data.count} 条未读`);
    document.querySelectorAll('.merchant-item[data-id]').forEach(merchant => {
      let dot = merchant.querySelector('.merchant-unread');
      if (!dot) { dot = document.createElement('span'); dot.className = 'merchant-unread'; merchant.append(dot); }
      const unread = data.merchant_counts[merchant.dataset.id] || 0;
      dot.hidden = !unread; dot.title = `${unread} 条未读提醒`; dot.setAttribute('aria-label', dot.title);
    });
    document.querySelectorAll('.merchant-group').forEach(group => {
      let dot = group.querySelector(':scope > summary .merchant-unread');
      if (!dot) { dot = document.createElement('span'); dot.className = 'merchant-unread'; group.querySelector('summary').append(dot); }
      const unread = [...group.querySelectorAll('.merchant-item')].reduce((sum, merchant) => sum + (data.merchant_counts[merchant.dataset.id] || 0), 0);
      dot.hidden = !unread; dot.title = `${unread} 条未读提醒`; dot.setAttribute('aria-label', dot.title);
    });
    const signature = JSON.stringify(data.items);
    if (signature !== itemsSignature) {
      itemsSignature = signature; list.replaceChildren(...data.items.map(itemLink));
      if (!data.items.length) { const empty = document.createElement('p'); empty.className = 'reminder-empty'; empty.textContent = '暂无未读消息'; list.append(empty); }
      nextBefore = data.next_before; more.hidden = !nextBefore;
    }
    const stamp = data.sync.last_synced_at;
    status.textContent = `${stamp ? '最近同步 ' + new Date(stamp).toLocaleString('zh-CN', {hour12: false}) : '等待首次同步'}${data.sync.queued ? ` · ${data.sync.queued} 个任务排队或同步中` : ''}`;
    if (prefs.sound_enabled && !audio) { prepareAudio(); }
  };
  const showToasts = events => {
    if (!events.length || document.visibilityState === 'hidden') return;
    let host = document.querySelector('.reminder-toasts');
    if (!host) { host = document.createElement('div'); host.className = 'reminder-toasts'; host.setAttribute('aria-live', 'polite'); }
    const modal = document.querySelector('dialog[open]');
    (drawer.open ? drawer : modal || document.body).append(host);
    // 每批只显示最近三条；全部消息仍保留在铃铛列表。
    events.slice(-3).forEach(item => {
      const toast = document.createElement('div'); toast.className = 'reminder-toast';
      const close = document.createElement('button'); close.type = 'button'; close.className = 'reminder-toast-close'; close.textContent = '×'; close.setAttribute('aria-label', '收起这条提醒');
      close.addEventListener('click', () => toast.remove());
      toast.append(itemLink(item), close); host.append(toast);
      setTimeout(() => toast.remove(), 8000);
    });
    while (host.children.length > 3) host.firstElementChild.remove();
  };
  channel?.addEventListener('message', event => {
    if (event.data?.type === 'hello' && isLeader && feed) send({type: 'feed', data: feed});
    if (event.data?.type === 'feed') paint(event.data.data);
    if (event.data?.type === 'sound') playOnce(event.data.id);
    if (event.data?.type === 'refresh' && isLeader) nextPoll = 0;
  });
  const poll = async () => {
    if (inFlight || stopped || !navigator.onLine) return;
    inFlight = true;
    try {
      const data = await request(root.dataset.feed + (cursor === null ? '' : `?since=${cursor}`));
      const lease = storageGet('leader');
      if (lease && lease.tab !== tab && lease.until > Date.now()) return;
      if (String(data.user_id) !== user) { stopped = true; status.textContent = '登录账号已变化，请刷新页面'; return; }
      paint(data); send({type: 'feed', data});
      if (cursor !== null && data.new_events.length) {
        showToasts(data.new_events);
        const id = data.new_events[data.new_events.length - 1].id;
        playOnce(id); send({type: 'sound', id});
      }
      cursor = data.cursor; failures = 0;
      const ownLease = storageGet('leader');
      if (ownLease?.tab === tab) storageSet('leader', {...ownLease, cursor});
      nextPoll = Date.now() + (document.visibilityState === 'visible' ? 20000 + Math.random() * 4000 - 2000 : 60000);
    } catch (error) {
      status.textContent = error.message;
      nextPoll = Date.now() + Math.min(300000, 30000 * 2 ** failures++);
    } finally { inFlight = false; }
  };
  const tick = async () => {
    if (stopped || !navigator.onLine) return;
    const owned = await lock('leader', async () => {
      const lease = storageGet('leader');
      const visible = document.visibilityState === 'visible';
      if (lease && lease.tab !== tab && lease.until > Date.now() && !(visible && lease.hidden)) { isLeader = false; return false; }
      if (!isLeader) {
        isLeader = true;
        // 活跃标签之间交接游标；网页全部关闭或租约过期后重新建立静音基线。
        cursor = lease && lease.until > Date.now() ? lease.cursor ?? null : null;
        nextPoll = 0;
      }
      storageSet('leader', {tab, until: Date.now() + 7000, hidden: !visible, cursor});
      return true;
    });
    if (owned && isLeader && Date.now() >= nextPoll) await poll();
  };
  bell.addEventListener('click', () => { drawer.showModal(); send({type: 'refresh'}); nextPoll = 0; tick(); });
  root.querySelector('[data-reminder-close]').addEventListener('click', () => drawer.close());
  drawer.addEventListener('click', event => {
    if (event.target === drawer && event.clientX < drawer.getBoundingClientRect().left) drawer.close();
  });
  soundButton.addEventListener('click', async () => {
    const mute = prefs.sound_enabled && audio?.state === 'running';
    soundButton.disabled = true;
    try {
      if (!mute) await prepareAudio();
      prefs.sound_enabled = !mute;
      soundState();
      const saved = await savePreferences({sound_enabled: !mute});
      if (!pendingPreferences) prefs = saved;
      soundState();
      if (!mute) chime();
      nextPoll = 0; send({type: 'refresh'}); tick();
    } catch (error) { soundStatus.textContent = error.message; }
    finally { soundButton.disabled = false; }
  });
  volume.addEventListener('input', () => { prefs.volume = Number(volume.value); soundState(); });
  volume.addEventListener('change', async () => {
    try {
      const saved = await savePreferences({volume: Number(volume.value)});
      if (!pendingPreferences) prefs = saved;
      soundState(); send({type: 'refresh'}); nextPoll = 0;
    }
    catch (error) { soundStatus.textContent = error.message; }
  });
  ['pointerdown', 'keydown'].forEach(type => document.addEventListener(type, event => {
    if (prefs.sound_enabled && audio?.state !== 'running' && !event.target.closest('[data-reminder-sound]')) prepareAudio();
  }, {capture: true}));
  more.addEventListener('click', async () => {
    if (!nextBefore) return;
    more.disabled = true;
    try {
      const data = await request(root.dataset.feed + `?before=${nextBefore}`);
      list.append(...data.items.map(itemLink)); nextBefore = data.next_before; more.hidden = !nextBefore;
    } catch (error) { status.textContent = error.message; }
    finally { more.disabled = false; }
  });
  const markRead = async (id, through) => {
    if (!Number(through)) return;
    try {
      await request(root.dataset.read, {complaint_id: id, through});
      nextPoll = 0; send({type: 'refresh'}); tick();
    } catch (error) { status.textContent = error.message; }
  };
  window.addEventListener('message', event => {
    const frame = document.querySelector('#complaint-dialog iframe');
    if (event.origin === location.origin && event.source === frame?.contentWindow && event.data?.type === 'complaint-updated') {
      markRead(event.data.id, event.data.reminderThrough);
    }
  });
  const detail = document.querySelector('.chat-detail');
  if (detail) markRead(detail.dataset.complaintId, detail.dataset.reminderThrough);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') nextPoll = 0; tick(); });
  window.addEventListener('online', () => { nextPoll = 0; tick(); });
  window.addEventListener('offline', () => { status.textContent = '网络已断开，恢复后继续检查'; });
  window.addEventListener('pagehide', event => {
    stopped = true;
    if (storageGet('leader')?.tab === tab) storageSet('leader', null);
    if (event.persisted) audio?.suspend();
    else { channel?.close(); audio?.close(); }
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted) { stopped = false; isLeader = false; cursor = null; nextPoll = 0; tick(); }
  });
  send({type: 'hello'});
  tick();
  setInterval(tick, 2000);
})();
