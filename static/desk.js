// 仅预填表单：证书归属、有效期和私钥配套仍由保存时的后端校验。
function certificateSerial(pem) {
  const match = pem.trim().match(/^-----BEGIN CERTIFICATE-----\s+([A-Za-z0-9+/=\s]+)-----END CERTIFICATE-----$/);
  if (!match) throw new Error('请上传有效的 PEM 证书文件');
  const bytes = Uint8Array.from(atob(match[1].replace(/\s/g, '')), char => char.charCodeAt(0));
  const read = (offset, limit) => {
    if (offset + 2 > limit) throw new Error('证书内容不完整');
    const tag = bytes[offset++];
    let size = bytes[offset++];
    if (size & 0x80) {
      const count = size & 0x7f;
      if (!count || count > 4 || offset + count > limit) throw new Error('证书格式无法读取');
      size = 0;
      for (let i = 0; i < count; i++) size = size * 256 + bytes[offset++];
    }
    if (offset + size > limit) throw new Error('证书内容不完整');
    return { tag, start: offset, end: offset + size };
  };
  const certificate = read(0, bytes.length);
  if (certificate.tag !== 0x30 || certificate.end !== bytes.length) throw new Error('证书格式无法读取');
  const body = read(certificate.start, certificate.end);
  if (body.tag !== 0x30) throw new Error('证书格式无法读取');
  const algorithm = read(body.end, certificate.end);
  const signature = read(algorithm.end, certificate.end);
  if (algorithm.tag !== 0x30 || signature.tag !== 0x03 || signature.end !== certificate.end) {
    throw new Error('证书格式无法读取');
  }
  let serial = read(body.start, body.end);
  if (serial.tag === 0xa0) serial = read(serial.end, body.end);
  if (serial.tag !== 0x02 || serial.start === serial.end || (bytes[serial.start] & 0x80)) {
    throw new Error('无法读取证书序列号');
  }
  return Array.from(bytes.slice(serial.start, serial.end), byte => byte.toString(16).padStart(2, '0'))
    .join('').replace(/^0+/, '').toUpperCase() || '0';
}

document.querySelectorAll('[data-credential-upload]').forEach(field => {
  const input = field.querySelector('input[type="file"]');
  const name = field.querySelector('[data-file-name]');
  const caption = field.querySelector('[data-file-caption]');
  const clear = field.querySelector('[data-file-clear]');
  const status = field.querySelector('[data-file-status]');
  const select = field.querySelector('[data-file-select]');
  const savedName = field.dataset.savedName || '';
  const savedCaption = field.dataset.savedCaption || '';
  const target = input.form.elements.namedItem(input.dataset.certificateTarget || '');
  const preview = field.querySelector('[data-certificate-preview]');
  let readVersion = 0;
  let autoValue = null;
  let previousValue = target ? target.value : '';
  const readCertificate = async file => {
    const version = ++readVersion;
    if (!target) return;
    if (autoValue !== null && target.value === autoValue) target.value = previousValue;
    autoValue = null;
    preview.hidden = true;
    preview.classList.remove('error-text');
    if (!file) return;
    const valueBeforeRead = target.value;
    const show = (text, error = false) => {
      preview.textContent = text;
      preview.classList.toggle('error-text', error);
      preview.hidden = false;
    };
    try {
      if (!file.size || file.size > 64 * 1024) throw new Error('请选择非空 PEM 文件，最大 64 KB');
      show('正在读取证书…');
      const pem = await file.text();
      if (version !== readVersion || input.files[0] !== file) return;
      if (input.dataset.allowPublicKey && /^\s*-----BEGIN (RSA )?PUBLIC KEY-----/.test(pem)) {
        show('公钥文件不含公钥 ID，请填写对应的 PUB_KEY_ID。');
        return;
      }
      const serial = certificateSerial(pem);
      if (target.value !== valueBeforeRead) {
        show('已读取序列号；已保留你在读取期间手动修改的内容。');
        return;
      }
      previousValue = valueBeforeRead;
      target.value = serial;
      autoValue = serial;
      show('已读取并填入证书序列号，保存后生效。');
    } catch (error) {
      if (version === readVersion && input.files[0] === file) {
        show('未能读取证书序列号，请检查文件；已保留原填写值。', true);
      }
    }
  };
  const update = () => {
    const file = input.files[0];
    name.textContent = file ? file.name : savedName || '未选择文件';
    name.title = file ? file.name : savedName;
    caption.textContent = file ? `${Math.max(1, Math.ceil(file.size / 1024))} KB · ${savedName ? '保存后替换现有配置' : '保存时上传'}` : savedCaption || 'PEM 格式，最大 64 KB';
    status.textContent = file ? '待保存' : savedName ? '已配置' : '未配置';
    status.classList.toggle('amber', Boolean(file));
    status.classList.toggle('processed', !file && Boolean(savedName));
    status.classList.toggle('neutral', !file && !savedName);
    select.textContent = file ? '重新选择' : savedName ? '更换文件' : '选择文件';
    clear.hidden = !file;
    field.classList.toggle('has-selected-file', Boolean(file));
    field.classList.toggle('has-saved-file', !file && Boolean(savedName));
    readCertificate(file);
  };
  input.addEventListener('change', update);
  clear.addEventListener('click', () => {
    input.value = '';
    update();
    input.focus();
  });
  update();
});

document.querySelectorAll('[data-merchant-config]').forEach(form => {
  const mode = form.querySelector('[name="access_mode"]');
  const channelFields = form.querySelector('[data-channel-fields]');
  const credentials = form.querySelector('[data-direct-credentials]');
  const update = () => {
    const usesChannel = mode.value === 'channel';
    channelFields.hidden = !usesChannel;
    credentials.hidden = usesChannel;
    channelFields.querySelectorAll('input,select,textarea').forEach(input => { input.disabled = !usesChannel; });
    credentials.querySelectorAll('input,select,textarea').forEach(input => { input.disabled = usesChannel; });
    form.querySelector('[name="channel"]').required = usesChannel;
    form.querySelector('label[for="id_mch_id"]').textContent = usesChannel ? '微信子商户号:' : '微信商户号:';
  };
  mode.addEventListener('change', update);
  update();
});

document.querySelectorAll('[data-toggle]').forEach(button => {
  button.addEventListener('click', () => {
    const target = document.getElementById(button.dataset.toggle);
    target.hidden = !target.hidden;
    button.setAttribute('aria-expanded', String(!target.hidden));
  });
});
document.querySelectorAll('form').forEach(form => {
  const content = form.querySelector('textarea[name="content"]');
  const count = form.querySelector('.character-count');
  if (content && count) content.addEventListener('input', () => { count.textContent = `${[...content.value].length} / 500`; });
  const input = form.querySelector('[data-evidence]');
  if (input) {
    const output = form.querySelector('.upload-results');
    const media = form.querySelector('[name="media"]');
    const ids = media ? JSON.parse(media.value || '[]') : [];
    const render = (message = '') => {
      output.replaceChildren();
      ids.forEach((id, index) => {
        const row = document.createElement('p'); row.textContent = `图片 ${index + 1} · ${id}`;
        const remove = document.createElement('button'); remove.type='button'; remove.textContent='移除';
        remove.addEventListener('click', () => { ids.splice(index,1); render(); });
        row.append(remove); output.append(row);
      });
      if (message) {
        const status = document.createElement('p'); status.textContent = message; output.append(status);
      }
      if (media) media.value = JSON.stringify(ids);
    };
    render();
    let uploading = false;
    const uploadFiles = async files => {
      if (uploading) return;
      if (files.length + ids.length > 4) { render('最多上传4张图片'); input.value = ''; return; }
      uploading = true;
      input.disabled = true;
      form.querySelectorAll('button[data-send]').forEach(button => { button.disabled = true; });
      try {
        for (const file of files) {
          if (file.size > 2 * 1024 * 1024) throw new Error('图片大小不能超过2MB');
          const data = new FormData(); data.append('file', file);
          render(`正在上传 ${file.name}…`);
          const response = await fetch(form.dataset.uploadUrl, { method:'POST', body:data,
            headers:{'X-CSRFToken':form.querySelector('[name="csrfmiddlewaretoken"]').value}, credentials:'same-origin' });
          if (response.redirected) throw new Error('登录已过期，请刷新后重新登录');
          const result = await response.json();
          if (!response.ok) throw new Error(result.error || '图片上传失败');
          ids.push(result.media_id);
          render();
        }
      } catch (error) { render(error.message); }
      finally { uploading=false; input.disabled=false; input.value=''; form.querySelectorAll('button[data-send]').forEach(button => { button.disabled=false; }); }
    };
    input.addEventListener('change', () => uploadFiles([...input.files]));
    if (content && form.hasAttribute('data-paste-images')) {
      content.placeholder = '输入回复，可直接粘贴图片…';
      content.addEventListener('paste', event => {
        const files = [...(event.clipboardData?.items || [])]
          .filter(item => item.kind === 'file' && item.type.startsWith('image/'))
          .map(item => item.getAsFile()).filter(Boolean);
        if (!files.length) return;
        event.preventDefault();
        if (uploading) {
          render('图片正在上传，请稍候再粘贴');
          return;
        }
        uploadFiles(files);
      });
    }
  }
  form.addEventListener('submit', event => {
    if (!form.checkValidity()) return;
    const button = event.submitter;
    if (button) { setTimeout(() => { button.disabled=true; button.textContent='提交中…'; },0); }
  });
});

// 原生弹窗承载现有详情/表单，内部跳转不改变外层列表。
const complaintDialog = document.getElementById('complaint-dialog');
if (complaintDialog) {
  const overviewStatsNode = document.getElementById('overview-merchant-stats');
  const overviewMerchantStats = overviewStatsNode ? JSON.parse(overviewStatsNode.textContent) : null;
  const frame = complaintDialog.querySelector('iframe');
  const loading = complaintDialog.querySelector('.dialog-loading');
  const listPane = document.querySelector('.shell > .main');
  let opener;
  let scrollPosition = 0;
  const openComplaint = (url, element) => {
    opener = element;
    scrollPosition = listPane ? listPane.scrollTop : window.scrollY;
    loading.hidden = false;
    loading.textContent = '正在加载投诉…';
    frame.hidden = true;
    frame.src = url;
    complaintDialog.showModal();
    document.documentElement.classList.add('complaint-dialog-open');
  };
  document.addEventListener('desk:open-complaint', event => {
    const url = new URL(event.detail.url, location.origin);
    if (url.origin === location.origin && /^\/merchants\/\d+\/complaints\/\d+\/$/.test(url.pathname)) {
      openComplaint(url.href, event.detail.opener);
    }
  });
  document.querySelectorAll('.complaint-row').forEach(row => {
    row.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return;
      if (event.target.closest('a') && !event.target.closest('[data-open-complaint]')) return;
      event.preventDefault();
      openComplaint(row.dataset.detailUrl, row.querySelector('[data-open-complaint]'));
    });
  });
  frame.addEventListener('load', () => {
    if (!complaintDialog.open || !frame.getAttribute('src')) return;
    try {
      if (!frame.contentDocument?.body?.childElementCount) throw new Error('empty');
    } catch {
      loading.textContent = '详情加载失败，请关闭后重试。';
      return;
    }
    loading.hidden = true;
    frame.hidden = false;
  });
  complaintDialog.querySelector('.dialog-close').addEventListener('click', () => complaintDialog.close());
  complaintDialog.addEventListener('click', event => {
    if (event.target !== complaintDialog) return;
    const box = complaintDialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) complaintDialog.close();
  });
  complaintDialog.addEventListener('close', () => {
    document.documentElement.classList.remove('complaint-dialog-open');
    frame.removeAttribute('src');
    opener?.focus({preventScroll: true});
    if (listPane) listPane.scrollTop = scrollPosition;
    else window.scrollTo(0, scrollPosition);
  });
  window.addEventListener('message', event => {
    if (event.origin !== location.origin || event.source !== frame.contentWindow) return;
    if (event.data?.type === 'close-complaint') {
      complaintDialog.close();
      return;
    }
    if (event.data?.type !== 'complaint-updated') return;
    const data = event.data;
    const row = document.querySelector(`.complaint-row[data-complaint-id="${data.id}"]`);
    if (row) {
      const badge = row.querySelector('[data-complaint-state]');
      badge.className = `badge ${data.state.toLowerCase()}`;
      badge.textContent = data.label;
      row.querySelector('[data-incoming]').hidden = !data.incoming;
    }
    if (overviewMerchantStats) {
      const previous = overviewMerchantStats[data.merchantId] || {total: 0, pending: 0, processing: 0, incoming: 0};
      Object.entries(data.stats).forEach(([key, value]) => {
        const count = document.querySelector(`[data-stat="${key}"]`);
        if (count) count.textContent = Number(count.textContent) + value - previous[key];
      });
      overviewMerchantStats[data.merchantId] = {...data.stats};
    } else {
      Object.entries(data.stats).forEach(([key, value]) => {
        const count = document.querySelector(`[data-stat="${key}"]`);
        if (count) count.textContent = value;
      });
    }
  });
  if (complaintDialog.dataset.initialUrl) openComplaint(complaintDialog.dataset.initialUrl);
}
if (window.parent !== window && document.documentElement.classList.contains('embedded-document')) {
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !event.defaultPrevented) {
      event.preventDefault();
      window.parent.postMessage({type: 'close-complaint'}, location.origin);
    }
  });
}
const chatDetail = document.querySelector('.chat-detail');
if (chatDetail) {
  const info = chatDetail.querySelector('.complaint-info');
  const narrowScreen = window.matchMedia('(max-width: 720px)');
  const adaptInfo = () => { if (info) info.open = !narrowScreen.matches; };
  adaptInfo();
  narrowScreen.addEventListener('change', adaptInfo);
  const conversation = chatDetail.querySelector('.chat-conversation');
  conversation.scrollTop = conversation.scrollHeight;
  if (window.parent !== window) {
    window.parent.postMessage({type: 'complaint-updated', id: chatDetail.dataset.complaintId,
      merchantId: chatDetail.dataset.merchantId, reminderThrough: chatDetail.dataset.reminderThrough,
      state: chatDetail.dataset.state, label: chatDetail.dataset.stateLabel,
      incoming: chatDetail.dataset.incoming === 'true',
      stats: JSON.parse(document.getElementById('complaint-stats').textContent)}, location.origin);
  }
}

// 抽屉开关只控制本页布局，默认状态由服务端按页面类型给出。
document.querySelectorAll('.shell[data-sidebar-open]').forEach(shell => {
  const sidebar = shell.querySelector('[data-sidebar-navigation]');
  const toggle = shell.querySelector('[data-sidebar-toggle]');
  const close = shell.querySelector('[data-sidebar-close]');
  const main = shell.querySelector(':scope > .main');
  const mobile = window.matchMedia('(max-width: 720px)');
  let open = shell.dataset.sidebarOpen === 'true';
  const render = () => {
    shell.dataset.sidebarOpen = String(open);
    sidebar.inert = !open;
    sidebar.setAttribute('aria-hidden', String(!open));
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? '收起商户导航' : '展开商户导航');
    toggle.title = open ? '收起商户导航' : '展开商户导航';
    main.inert = open && mobile.matches;
  };
  const setOpen = value => {
    if (!value) toggle.focus({preventScroll: true});
    open = value;
    render();
  };
  toggle.addEventListener('click', () => setOpen(!open));
  close.addEventListener('click', () => setOpen(false));
  window.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || !open ||
        document.querySelector('dialog[open], .sort-ghost')) return;
    event.preventDefault();
    setOpen(false);
  });
  mobile.addEventListener('change', render);
  render();
});

// 侧栏支持按主体或按商户显示；首次默认主体全部展开，切换只操作本地界面。
document.querySelectorAll('[data-sidebar-navigation]').forEach(sidebar => {
  const container = sidebar.querySelector('[data-merchant-groups]');
  const flat = sidebar.querySelector('[data-merchant-flat]');
  const groups = [...container.querySelectorAll('.merchant-group')];
  const toggle = sidebar.querySelector('[data-merchant-groups-toggle]');
  const viewButtons = [...sidebar.querySelectorAll('[data-sidebar-view]')];
  const count = sidebar.querySelector('[data-sidebar-count]');
  let mode = 'entity';
  let closed = [];
  try {
    const saved = JSON.parse(sessionStorage.getItem(sidebar.dataset.storageKey) || 'null');
    if (saved && ['entity', 'merchant'].includes(saved.mode)) mode = saved.mode;
    if (Array.isArray(saved?.closed)) closed = saved.closed;
  } catch (_) { /* 禁用浏览器存储时仍可正常展开和折叠。 */ }
  const persist = () => {
    try {
      sessionStorage.setItem(sidebar.dataset.storageKey,
        JSON.stringify({mode, closed: groups.filter(group => !group.open).map(group => group.dataset.entity)}));
    } catch (_) { /* 存储不可用不影响页面操作。 */ }
  };
  const update = () => {
    sidebar.dataset.mode = mode;
    container.hidden = mode !== 'entity';
    flat.hidden = mode !== 'merchant';
    viewButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.sidebarView === mode)));
    count.textContent = mode === 'entity' ? groups.length : flat.querySelectorAll('.merchant-item').length;
    count.title = mode === 'entity' ? '主体数量' : '商户数量';
    if (toggle) {
      const allOpen = groups.length > 0 && groups.every(group => group.open);
      toggle.hidden = mode !== 'entity';
      toggle.textContent = allOpen ? '全部折叠' : '全部展开';
      toggle.setAttribute('aria-expanded', String(allOpen));
    }
  };
  groups.forEach(group => {
    group.open = !closed.includes(group.dataset.entity);
    group.addEventListener('toggle', () => {
      update();
      persist();
    });
  });
  viewButtons.forEach(button => button.addEventListener('click', () => {
    const next = button.dataset.sidebarView;
    if (next === mode) return;
    mode = next;
    if (mode === 'entity') groups.forEach(group => { group.open = true; });
    update();
    persist();
  }));
  if (toggle) toggle.addEventListener('click', () => {
    const expand = !groups.every(group => group.open);
    groups.forEach(group => { group.open = expand; });
    update();
    persist();
  });
  update();
});

// 分组侧栏只调整本组商户在完整排序中的位置，其他主体保持原顺序。
const merchantOrderNode = document.getElementById('merchant-sort-order');
let merchantSortOrder = merchantOrderNode ? JSON.parse(merchantOrderNode.textContent) : null;

// 拖动调整商户号顺序：按住后卡片浮起跟随指针，其余项平滑让位，松手落回空位并保存；失败则恢复原顺序。
const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
let sortEndedAt = 0;
// 拖动松手后浏览器仍会补发一次 click，侧栏是链接，需吞掉以免跳转。
document.addEventListener('click', event => {
  if (Date.now() - sortEndedAt < 400) { event.preventDefault(); event.stopPropagation(); }
}, true);
// FLIP：记录位置 → 调整 DOM → 从旧位置平滑移到新位置。
const animateReorder = (container, change) => {
  const children = [...container.children].filter(item => item.dataset.id);
  const before = new Map(children.map(item => [item, item.getBoundingClientRect()]));
  change();
  if (reduceMotion.matches) return;
  children.forEach(item => {
    const old = before.get(item);
    const now = item.getBoundingClientRect();
    const dx = old.left - now.left;
    const dy = old.top - now.top;
    if (!dx && !dy) return;
    item.animate([{transform: `translate(${dx}px, ${dy}px)`}, {transform: 'translate(0, 0)'}],
      {duration: 200, easing: 'cubic-bezier(.2, .8, .2, 1)'});
  });
};
const scrollParent = element => {
  for (let node = element; node && node !== document.body; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (/(auto|scroll)/.test(style.overflowY + style.overflowX) &&
        (node.scrollHeight > node.clientHeight || node.scrollWidth > node.clientWidth)) return node;
  }
  return document.scrollingElement;
};
document.querySelectorAll('[data-sortable]').forEach(list => {
  const isTable = list.tagName === 'TBODY';
  const items = container => [...container.children].filter(item => item.dataset.id);
  const horizontal = () => {
    // 只有横排的弹性布局（手机端侧栏）按左右判断；表格 tbody 的 flex-direction 默认值也是 row，不能只看它。
    const style = getComputedStyle(list);
    return style.display.includes('flex') && style.flexDirection === 'row';
  };
  let drag = null;
  list.addEventListener('dragstart', event => event.preventDefault());

  const makeGhost = (item, rect) => {
    let ghost;
    if (isTable) {
      // 表格行脱离表格会丢失列宽，包一层 table 并逐列固定宽度。
      ghost = document.createElement('table');
      const body = document.createElement('tbody');
      const row = item.cloneNode(true);
      [...item.children].forEach((cell, index) => { row.children[index].style.width = `${cell.getBoundingClientRect().width}px`; });
      body.appendChild(row);
      ghost.appendChild(body);
    } else {
      ghost = item.cloneNode(true);
      ghost.removeAttribute('href');
    }
    ghost.classList.add('sort-ghost');
    ghost.setAttribute('aria-hidden', 'true');
    Object.assign(ghost.style, {left: `${rect.left}px`, top: `${rect.top}px`, width: `${rect.width}px`, height: `${rect.height}px`});
    return ghost;
  };
  const follow = () => {
    // 锁定在列表方向上移动，不会拖出表格或侧栏。
    const dx = horizontal() ? drag.x - drag.startX : 0;
    const dy = horizontal() ? 0 : drag.y - drag.startY;
    drag.ghost.style.translate = `${dx}px ${dy}px`;
  };
  const reorder = () => {
    const element = document.elementFromPoint(drag.x, drag.y);
    const target = element && element.closest('[data-id]');
    if (!target || target === drag.item || target.parentElement !== list) return;
    const rect = target.getBoundingClientRect();
    const targetFirst = target.compareDocumentPosition(drag.item) & Node.DOCUMENT_POSITION_FOLLOWING;
    const pointer = horizontal() ? drag.x : drag.y;
    const middle = horizontal() ? rect.left + rect.width / 2 : rect.top + rect.height / 2;
    // 越过目标中线才换位：往前拖看前半段，往后拖看后半段，换位后不会来回抖动。
    if (targetFirst ? pointer > middle : pointer < middle) return;
    animateReorder(list, () => list.insertBefore(drag.item, targetFirst ? target : target.nextSibling));
  };
  const autoScroll = () => {
    if (!drag || !drag.started) return;
    const scroller = drag.scroller;
    const box = scroller === document.scrollingElement
      ? {top: 0, bottom: innerHeight, left: 0, right: innerWidth} : scroller.getBoundingClientRect();
    const edge = 48;
    const speed = gap => Math.min(18, Math.ceil(gap / 3));
    let dx = 0;
    let dy = 0;
    if (drag.y < box.top + edge) dy = -speed(box.top + edge - drag.y);
    else if (drag.y > box.bottom - edge) dy = speed(drag.y - box.bottom + edge);
    if (horizontal()) {
      if (drag.x < box.left + edge) dx = -speed(box.left + edge - drag.x);
      else if (drag.x > box.right - edge) dx = speed(drag.x - box.right + edge);
    }
    if (dx || dy) { scroller.scrollBy(dx, dy); reorder(); }
    drag.frame = requestAnimationFrame(autoScroll);
  };
  const start = () => {
    const {item} = drag;
    const rect = item.getBoundingClientRect();
    drag.started = true;
    drag.original = items(list);
    drag.ghost = makeGhost(item, rect);
    drag.scroller = scrollParent(list);
    document.body.appendChild(drag.ghost);
    item.classList.add('dragging');
    list.classList.add('sorting');
    document.documentElement.classList.add('sort-active');
    follow();
    requestAnimationFrame(() => drag && drag.ghost && drag.ghost.classList.add('lifted'));
    drag.frame = requestAnimationFrame(autoScroll);
    if (drag.touch && navigator.vibrate) navigator.vibrate(8);
  };
  const save = async (moved, before) => {
    const localIds = items(list).map(item => item.dataset.id);
    if (localIds.join() === before.map(item => item.dataset.id).join()) return;
    list.classList.add('sort-saving');
    moved.classList.add('sort-pending');
    try {
      let ids = localIds;
      if (list.dataset.sortScope === 'entity') {
        if (!merchantSortOrder || localIds.some(id => !merchantSortOrder.includes(id))) {
          throw new Error('商户列表已变化，请刷新页面后重新排序');
        }
        const groupIds = new Set(localIds);
        let position = 0;
        ids = merchantSortOrder.map(id => groupIds.has(id) ? localIds[position++] : id);
      }
      const body = new URLSearchParams();
      ids.forEach(id => body.append('ids', id));
      const response = await fetch(list.dataset.sortable, {method: 'POST', body, credentials: 'same-origin',
        headers: {'X-CSRFToken': list.dataset.csrf}});
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.error || '排序保存失败，请刷新后重试');
      }
      merchantSortOrder = ids;
      // 同页的另一个列表（侧栏 / 管理表格）跟着平滑调整。
      document.querySelectorAll('[data-sortable]').forEach(other => {
        if (other === list) return;
        const byId = new Map(items(other).map(item => [item.dataset.id, item]));
        animateReorder(other, () => ids.forEach(id => { if (byId.has(id)) other.appendChild(byId.get(id)); }));
      });
      document.querySelectorAll('[data-merchant-groups]').forEach(container => {
        const positions = new Map(ids.map((id, index) => [id, index]));
        const firstPosition = group => group.dataset.entity
          ? Math.min(...[...group.querySelectorAll('.merchant-item')].map(item => positions.get(item.dataset.id)))
          : Infinity;
        [...container.querySelectorAll('.merchant-group')]
          .sort((a, b) => firstPosition(a) - firstPosition(b))
          .forEach(group => container.appendChild(group));
      });
      moved.classList.remove('sort-pending');
      moved.classList.add('sort-saved');
      setTimeout(() => moved.classList.remove('sort-saved'), 900);
    } catch (error) {
      moved.classList.remove('sort-pending');
      animateReorder(list, () => before.forEach(item => list.appendChild(item)));
      alert(error.message);
    } finally {
      list.classList.remove('sort-saving');
    }
  };
  const finish = (cancelled = false) => {
    const current = drag;
    drag = null;
    clearTimeout(current.timer);
    cancelAnimationFrame(current.frame);
    if (!current.started) return;
    sortEndedAt = Date.now();
    document.documentElement.classList.remove('sort-active');
    list.classList.remove('sorting');
    if (cancelled) animateReorder(list, () => current.original.forEach(item => list.appendChild(item)));
    const {item, ghost} = current;
    const done = () => {
      ghost.remove();
      item.classList.remove('dragging');
      if (!cancelled) save(item, current.original);
    };
    if (reduceMotion.matches) { done(); return; }
    // 浮起的卡片落回空位后再显示原项。
    const slot = item.getBoundingClientRect();
    ghost.classList.remove('lifted');
    ghost.classList.add('settling');
    ghost.style.translate = `${slot.left - parseFloat(ghost.style.left)}px ${slot.top - parseFloat(ghost.style.top)}px`;
    let settled = false;
    const settle = () => { if (!settled) { settled = true; done(); } };
    ghost.addEventListener('transitionend', settle, {once: true});
    setTimeout(settle, 260);
  };

  list.addEventListener('pointerdown', event => {
    if (drag || event.button !== 0 || list.classList.contains('sort-saving')) return;
    const item = event.target.closest('[data-id]');
    if (!item || item.parentElement !== list) return;
    if (isTable && !event.target.closest('.drag-handle')) return;
    const touch = event.pointerType !== 'mouse';
    drag = {item, touch, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
      x: event.clientX, y: event.clientY, started: false};
    if (!touch) event.preventDefault();
    // 侧栏在触屏上要长按才开始，避免和滑动浏览冲突；表格手柄已禁用触摸滚动，可直接拖。
    else if (!isTable) drag.timer = setTimeout(() => { if (drag && !drag.started) start(); }, 320);
  });
  window.addEventListener('pointermove', event => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    drag.x = event.clientX;
    drag.y = event.clientY;
    if (!drag.started) {
      const distance = Math.hypot(drag.x - drag.startX, drag.y - drag.startY);
      if (drag.touch && !isTable) { if (distance > 8) finish(); return; }
      if (distance > 4) start(); else return;
    }
    follow();
    reorder();
  });
  window.addEventListener('pointerup', event => { if (drag && event.pointerId === drag.pointerId) finish(); });
  window.addEventListener('pointercancel', event => { if (drag && event.pointerId === drag.pointerId) finish(true); });
  window.addEventListener('keydown', event => { if (drag && drag.started && event.key === 'Escape') finish(true); });
  // 拖动中阻止触屏页面滚动。
  window.addEventListener('touchmove', event => { if (drag && drag.started) event.preventDefault(); }, {passive: false});
});
