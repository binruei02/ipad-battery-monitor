(() => {
  'use strict';
  const $ = (s) => document.querySelector(s);
  const DONE_KEY = 'ipadBatt.done.v1';
  const PREF_KEY = 'ipadBatt.pref.v2';
  const REFRESH_MS = 5 * 60 * 1000;
  // 每 30 分鐘抓一次；保留排程與發布延遲空間，超過 70 分鐘才提醒「可能延遲」
  const STALE_DATA_MIN = 70;
  const APP_VERSION = '1.4.12'; // 改版時同步改 sw.js、version.json、index.html 的 ?v=
  const FLAG = {
    critical: { t: '電量危險', c: 'var(--crit)' },
    low: { t: '電量偏低', c: 'var(--low)' },
    night: { t: '半夜沒充飽', c: 'var(--night)' },
    persist: { t: '連續低電量', c: 'var(--crit)' },
    stale: { t: '很久沒回報', c: 'var(--stale)' },
  };
  const PROBLEM = ['critical', 'low', 'night', 'persist'];
  let data = null;
  let dataReadFailed = false;
  let done = load(DONE_KEY, {});
  // 套用含教師機的新預設；保留舊版「隱藏已檢查」設定。
  const pref = Object.assign({ showTeacher: true, hideDone: !!load('ipadBatt.pref.v1', {})?.hideDone }, load(PREF_KEY, {}));

  function load(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } }
  function save(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* 無痕模式 */ } }
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function color(d) {
    if (d.flags.includes('stale')) return 'var(--stale)';
    if (d.battery == null) return 'var(--stale)';
    if (d.battery < data.thresholds.critical) return 'var(--crit)';
    if (d.battery < data.thresholds.low) return 'var(--low)';
    return 'var(--ok)';
  }
  function ago(iso) {
    if (!iso) return '從未回報';
    const m = Math.max(0, (Date.now() - Date.parse(iso)) / 60000);
    if (m < 1) return '剛剛';
    if (m < 60) return `${Math.round(m)} 分鐘前`;
    if (m < 60 * 24) return `${Math.round(m / 60)} 小時前`;
    const d = Math.round(m / 1440);
    return d < 60 ? `${d} 天前` : `${Math.round(d / 30)} 個月前`;
  }
  function when(iso) {
    if (!iso) return '—';
    return new Date(iso).toLocaleString('zh-TW', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
  }
  // 格號：名稱最後是「數字-數字」時（例：TEA-1-30）顯示 1-30，避免幾台都顯示成 30 分不出來
  const slotNo = (d) => {
    if (/^[ACDFGJOP]\d{2}$/.test(d.slotLabel || "")) return d.slotLabel;
    if (d.slot == null) return '—';
    const m = /(?:^|[-_])(\d+)[-_](\d+)$/.exec(d.name || '');
    return m && Number(m[2]) === d.slot ? `${Number(m[1])}-${String(d.slot).padStart(2, '0')}` : String(d.slot).padStart(2, '0');
  };
  const where = (d) => d.kind === 'other' ? d.name : `${d.cartLabel}${d.slot != null ? ` ${slotNo(d)} 號` : ''}`;
  const doneKey = (d) => `${d.id}@${d.reportedAt}`;
  const isDone = (d) => !!done[doneKey(d)];
  // 待檢查卡片：電量還夠、只是半夜沒充飽的，改用紫色（跟「半夜沒充飽」標籤同色），避免綠色被誤會成沒問題
  const todoColor = (d) => (color(d) === 'var(--ok)' && d.flags.includes('night') ? 'var(--night)' : color(d));
  const batt = (d, c = color(d)) => `<span class="batt" style="--c:${c};--p:${d.battery ?? 0}"><span>${d.battery ?? '?'}%</span></span>`;
  const tags = (d) => d.flags.filter((f) => FLAG[f]).map((f) => `<span class="tag" style="--t:${FLAG[f].c}">${FLAG[f].t}</span>`).join('');

  function toast(msg) {
    const t = $('#toast'); t.textContent = msg; t.classList.add('show');
    clearTimeout(toast.h); toast.h = setTimeout(() => t.classList.remove('show'), 2200);
  }

  async function fetchData() {
    const st = $('#status');
    try {
      const res = await fetch(`data.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!res.ok) throw new Error(res.status);
      data = await res.json();
      dataReadFailed = false;
      // 清掉已經不存在的打勾紀錄（平板回報新電量後，舊的勾自動失效）
      const valid = new Set(data.devices.map(doneKey));
      done = Object.fromEntries(Object.entries(done).filter(([k]) => valid.has(k)));
      save(DONE_KEY, done);
      render();
      return true;
    } catch (e) {
      dataReadFailed = true;
      st.className = 'status error';
      $('#statusText').textContent = data ? '讀取資料失敗，目前顯示上次資料，稍後會自動再試' : '讀取資料失敗，稍後會自動再試';
      return false;
    }
  }

  // 學校名稱與門檻數字來自 config.json（由 fetch_jamf.py 寫進 data.json）
  function applyConfig() {
    const sc = data.school || {}, th = data.thresholds;
    document.querySelectorAll('[data-school]').forEach((el) => { if (sc[el.dataset.school]) el.textContent = sc[el.dataset.school]; });
    if (sc.shortName) document.title = `iPad 電量監控站｜${sc.shortName}${sc.team || ''}`;
    const hm = (s) => (s ? s.replace(/^0(\d):/, '$1:') : s);
    const v = { low: th.low, critical: th.critical, lowMinus1: th.low - 1, nightFull: th.nightFull,
      staleDays: Math.round(th.staleHours / 24), nightStart: hm(th.nightStart), nightEnd: hm(th.nightEnd) };
    document.querySelectorAll('[data-t]').forEach((el) => { if (v[el.dataset.t] != null) el.textContent = v[el.dataset.t]; });
  }

  function renderStatus() {
    if (dataReadFailed) return;
    const age = (Date.now() - Date.parse(data.generatedAt)) / 60000;
    $('#status').className = 'status ' + (age < STALE_DATA_MIN ? 'fresh' : 'old');
    $('#statusText').textContent = `資料更新於 ${when(data.generatedAt)}（${ago(data.generatedAt)}）${data.inventoryCommandAt ? `・${ago(data.inventoryCommandAt)}已請平板回報` : ''}${age >= STALE_DATA_MIN ? '・自動更新可能延遲' : ''}`;
  }

  const isStale = (d) => d.flags.includes('stale');
  const reportAge = (d) => d.reportedAt ? `${ago(d.reportedAt)}回報` : '從未回報';
  const TODO_GROUPS = [
    { key: 'attention', title: '要注意的平板', empty: '目前沒有要注意的平板。' },
    { key: 'stale', title: '很久沒回報的平板', empty: '目前沒有很久沒回報的平板。' },
  ];

  const isCartDevice = (d) => d.kind === 'student' || (d.kind === 'other' && d.slot != null && d.cart !== 'OTHER');

  function todoGroups(includeTeacher = pref.showTeacher, includeOther = true) {
    const eligible = data.devices.filter((d) =>
      isCartDevice(d) || (includeTeacher && d.kind === 'teacher') || (includeOther && d.kind === 'other' && isStale(d)));
    return {
      attention: eligible.filter(isProblem)
        .sort((a, b) => (isDone(a) - isDone(b)) || ((b.flags.includes('critical') || b.flags.includes('persist')) - (a.flags.includes('critical') || a.flags.includes('persist'))) || (a.battery - b.battery)),
      stale: eligible.filter(isStale)
        .sort((a, b) => (isDone(a) - isDone(b)) || cartIndex(a.cartLabel) - cartIndex(b.cartLabel) || (a.slot ?? 999) - (b.slot ?? 999) || a.name.localeCompare(b.name)),
    };
  }

  function renderTiles() {
    const s = data.summary, th = data.thresholds;
    const lowAll = data.devices.filter((d) => d.battery != null && d.battery < data.thresholds.low && !d.flags.includes('stale')).length;
    const tiles = [
      { n: todoGroups(false, false).attention.length, l: '學生機要檢查', sub: '充電車上電量有狀況', c: 'var(--brand)', go: '#todo' },
      { n: data.devices.filter((d) => isCartDevice(d) && d.flags.includes('critical') && !d.flags.includes('stale')).length, l: `學生機低於 ${th.critical}%`, sub: '最優先處理', c: 'var(--crit)', go: '#todo' },
      { n: data.devices.filter((d) => d.flags.includes('night')).length, l: '半夜沒充飽', sub: `${nightRange()} 回報不到 ${th.nightFull}%`, c: 'var(--night)', go: '#todo' },
      { n: lowAll, l: `全校低於 ${th.low}%`, sub: `含老師機・共 ${s.total} 台`, c: 'var(--low)', go: '#carts' },
      { n: s.stale, l: `${staleDays()} 天以上沒回報`, sub: '電量資料已過期', c: 'var(--stale)', go: '#staleList' },
    ];
    $('#tiles').innerHTML = tiles.map((t, i) => `<button class="tile" data-go="${t.go}" style="--c:${t.c}"><div class="num">${t.n}</div><div class="lbl">${t.l}</div><small>${t.sub}</small></button>`).join('');
    $('#tiles').querySelectorAll('.tile').forEach((b) => b.addEventListener('click', () => document.querySelector(b.dataset.go).scrollIntoView({ behavior: 'smooth', block: 'start' })));
  }

  const staleDays = () => Math.round(data.thresholds.staleHours / 24);
  const nightRange = () => `${(data.thresholds.nightStart || '00:00').replace(/^0(\d):/, '$1:')}–${(data.thresholds.nightEnd || '07:30').replace(/^0(\d):/, '$1:')}`;

  function renderTodo() {
    const groups = todoGroups();
    $('#todo .hint').textContent = '分開查看電量異常和超過 ' + staleDays() + ' 天未回報的平板。很久沒回報的電量是舊資料；請先開機、充電並連 Wi-Fi。勾選「已檢查」後，有新回報時會自動取消。';
    $('#todoList').innerHTML = TODO_GROUPS.map(({ key, title, empty }) => {
      const all = groups[key];
      const items = pref.hideDone ? all.filter((d) => !isDone(d)) : all;
      const stale = key === 'stale';
      return `<section${stale ? ' id="todoStale"' : ''} style="grid-column: 1 / -1">
        <h3>${title}（${items.length}${items.length !== all.length ? `／${all.length}` : ''} 台）</h3>
        ${items.length ? `<div class="todo-list">${items.map((d) => `
          <div class="todo ${isDone(d) ? 'done' : ''}" style="--c:${todoColor(d)}">
            ${batt(d, todoColor(d))}
            <button class="open" data-id="${esc(d.id)}" type="button">
              <div class="where">${esc(where(d))}</div>
              <div class="meta">${esc(d.name)}・${reportAge(d)}${stale && d.battery != null ? '・電量為舊資料' : ''}${!stale && d.trend != null && d.trend !== 0 ? `・比上次${d.trend > 0 ? '多' : '少'} ${Math.abs(d.trend)}%` : ''}</div>
              <div class="tags">${stale ? `<span class="tag" style="--t:var(--stale)">${FLAG.stale.t}</span>` : tags(d)}</div>
            </button>
            <label class="done-box"><input type="checkbox" data-done="${esc(d.id)}" ${isDone(d) ? 'checked' : ''}>已檢查</label>
          </div>`).join('')}</div>` : `<div class="empty">${all.length ? '本類已檢查的平板目前已隱藏。' : empty}</div>`}
      </section>`;
    }).join('');
  }

  function renderCarts() {
    const groups = new Map();
    for (const d of data.devices) {
      const k = d.cartLabel; if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push(d);
    }
    const order = data.carts || [];  // 依 config.json 的車子順序排
    const keys = [...groups.keys()].sort((a, b) => (order.indexOf(a) + 99) % 99 - (order.indexOf(b) + 99) % 99);
    $('#carts').innerHTML = keys.map((k) => {
      const list = groups.get(k).sort((a, b) => (a.slot ?? 999) - (b.slot ?? 999) || a.name.localeCompare(b.name));
      const bad = list.filter((d) => !d.flags.includes('stale') && d.flags.some((f) => PROBLEM.includes(f))).length;
      const stale = list.filter((d) => d.flags.includes('stale')).length;
      return `<div class="cart"><div class="cart-head"><h3>${esc(k)}</h3>
        <span class="sum">${list.length} 台${bad ? `・<b>${bad} 台要注意</b>` : (stale ? '' : '・正常')}${stale ? `・${stale} 台沒回報` : ''}</span></div>
        <div class="slots">${list.map((d) => `<button class="slot ${d.flags.includes('stale') ? 'stale' : ''} ${!d.flags.includes('stale') && d.flags.some((f) => PROBLEM.includes(f)) ? 'flag' : ''}"
          style="--c:${color(d)};--p:${d.battery ?? 0};--o:${d.flags.includes('night') || d.flags.includes('persist') ? 'var(--night)' : color(d)}" data-id="${d.id}" type="button" title="${esc(d.name)}：${d.battery ?? '?'}%（${ago(d.reportedAt)}回報）">
          <span class="n">${slotNo(d)}</span><span class="v">${d.battery ?? '?'}</span></button>`).join('')}</div></div>`;
    }).join('');
  }

  function renderStale() {
    const all = data.devices.filter((d) => d.flags.includes('stale'));
    if (!all.length) { $('#staleList').innerHTML = `<div class="empty">全部平板 ${staleDays()} 天內都有回報 👍</div>`; return; }
    // 跟充電車總覽一樣依車分組（照 config.json 的車子順序），車內依格號排
    $('#staleList').innerHTML = cartGroups().map(([label, list]) => {
      const st = list.filter((d) => d.flags.includes('stale'));
      if (!st.length) return '';
      const items = st.map((d) => `<button class="stale-item" data-id="${d.id}" type="button" title="${esc(d.name)}">${d.kind === 'other' ? esc(d.name) : `${slotNo(d)} 號`}<small>${d.battery ?? '?'}%・${ago(d.reportedAt)}</small></button>`).join('');
      return `<div class="cart stale-cart"><div class="cart-head"><h3>${esc(label)}</h3>
        <span class="sum">${st.length} 台沒回報・共 ${list.length} 台</span></div>
        <div class="stale-items">${items}</div></div>`;
    }).join('');
  }

  function chart(hist) {
    if (!hist || hist.length < 2) return '<p class="chart-cap">電量紀錄還不夠多，監控站會持續累積（最多 14 天、80 筆）。</p>';
    const W = 560, H = 180, P = 28;
    const t0 = Date.parse(hist[0][0]), t1 = Date.parse(hist[hist.length - 1][0]);
    const x = (t) => P + ((Date.parse(t) - t0) / Math.max(1, t1 - t0)) * (W - P * 2);
    const y = (v) => H - P - (v / 100) * (H - P * 2);
    const pts = hist.map(([t, v]) => `${x(t).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
    return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="電量變化圖">
      <line x1="${P}" x2="${W - P}" y1="${y(data.thresholds.low)}" y2="${y(data.thresholds.low)}" stroke="#e8890c" stroke-dasharray="4 4"/>
      <text x="${P}" y="${y(data.thresholds.low) - 4}" font-size="11" fill="#e8890c">${data.thresholds.low}%</text>
      <line x1="${P}" x2="${W - P}" y1="${y(0)}" y2="${y(0)}" stroke="#ddd"/>
      <line x1="${P}" x2="${W - P}" y1="${y(100)}" y2="${y(100)}" stroke="#eee"/>
      <polyline points="${pts}" fill="none" stroke="#1f6f5c" stroke-width="2.5" stroke-linejoin="round"/>
      ${hist.map(([t, v]) => `<circle cx="${x(t)}" cy="${y(v)}" r="3.5" fill="#1f6f5c"><title>${when(t)}：${v}%</title></circle>`).join('')}
      <text x="${P}" y="${H - 6}" font-size="11" fill="#777">${when(hist[0][0])}</text>
      <text x="${W - P}" y="${H - 6}" font-size="11" fill="#777" text-anchor="end">${when(hist[hist.length - 1][0])}</text>
    </svg><p class="chart-cap">每個點是平板回報給 Jamf 的電量（最多 14 天、80 筆）。</p>`;
  }

  function advice(d) {
    if (d.flags.includes('stale')) return `這台超過 ${staleDays()} 天沒回報，電量是舊資料。請找到平板，接上充電線開機並連上 Wi-Fi，回報後就會更新。`;
    if (d.flags.includes('night')) return '這台半夜回報時電量未達門檻。若當時放在充電車上，請檢查充電線、接頭及插座，也可以換一條線試試看。';
    if (d.flags.includes('persist')) return `連續兩次回報都低於 ${data.thresholds.low}% 而且沒有明顯回升。若已放回充電車，請檢查充電線是否插好、線材是否損壞。`;
    if (d.flags.includes('critical')) return '電量非常低，下一堂課可能撐不住。如果它現在在充電車上，請確認充電線有插好（螢幕應該會出現充電閃電符號）。';
    if (d.flags.includes('low')) return '電量偏低。如果剛下課才放回車上是正常的；若放回車上好幾個小時還是偏低，就要檢查充電線。';
    return '電量正常 👍';
  }

  function openDetail(id) {
    const d = data.devices.find((x) => x.id === id); if (!d) return;
    $('#detailBody').innerHTML = `
      <h3>${esc(where(d))}</h3>
      <div class="tags" style="margin-top:6px">${tags(d) || '<span class="tag" style="--t:var(--ok)">正常</span>'}</div>
      <dl>
        <dt>目前電量</dt><dd>${batt(d)}</dd>
        <dt>Jamf Pro 裝置名稱</dt><dd>${esc(d.displayName || '尚未取得')}</dd>
        <dt>序號</dt><dd>${esc(d.serialNumber || '尚未取得')}</dd>
        <dt>班級／充電車</dt><dd>${esc(d.cartLabel || '—')}</dd>
        <dt>格號</dt><dd>${esc(slotNo(d))}</dd>
        <dt>資產標示</dt><dd>${esc(d.name)}</dd>
        <dt>機型</dt><dd>${esc(d.model)}</dd>
        <dt>電量回報時間</dt><dd>${when(d.reportedAt)}（${ago(d.reportedAt)}）</dd>
        <dt>最後連線時間</dt><dd>${when(d.contactAt)}（${ago(d.contactAt)}）</dd>
      </dl>
      <div class="advice">💡 ${advice(d)}</div>
      ${chart(d.history)}`;
    $('#detail').showModal();
  }

  // Periods are calendar boundaries in Taiwan, independent of the browser's timezone.
  const TAIPEI_OFFSET = 8 * 3600000, DAY = 24 * 3600000;
  const USAGE_PERIODS = [
    ['day', '今天'], ['week', '本週'], ['month', '本月'], ['term', '本學期'],
  ];
  const usageDate = new Intl.DateTimeFormat('zh-TW', { timeZone: 'Asia/Taipei', year: 'numeric', month: 'numeric', day: 'numeric' });
  let usagePeriod = 'month';
  let usageOpen = new Set();

  function usageWindows(now) {
    const local = new Date(now + TAIPEI_OFFSET);
    const year = local.getUTCFullYear(), month = local.getUTCMonth(), dayOfMonth = local.getUTCDate();
    const start = (y, m, d) => Date.UTC(y, m, d) - TAIPEI_OFFSET;
    const day = start(year, month, dayOfMonth);
    return {
      day,
      week: day - ((local.getUTCDay() + 6) % 7) * DAY,
      month: start(year, month, 1),
      term: month >= 7 ? start(year, 7, 1) : month >= 1 ? start(year, 1, 1) : start(year - 1, 7, 1),
    };
  }

  function lastUsageReport(d, through) {
    const stamps = [d.reportedAt, ...(Array.isArray(d.history) ? d.history.map((p) => p?.[0]) : [])];
    return stamps.reduce((latest, stamp) => {
      const t = typeof stamp === 'string' ? Date.parse(stamp) : NaN;
      return Number.isFinite(t) && t <= through && t > latest ? t : latest;
    }, -Infinity);
  }

  const usagePct = (n, total) => total ? `${(n * 100 / total).toLocaleString('zh-TW', { maximumFractionDigits: 1 })}%` : '—';

  function renderUsage() {
    if (!data) return;
    const now = Date.now();
    const through = Math.min(now, Date.parse(data.generatedAt));
    const starts = usageWindows(now);
    const last = new Map(data.devices.map((d) => [d, lastUsageReport(d, through)]));
    const carts = cartGroups();
    const total = data.devices.length;
    const overdue = data.devices.filter(isStale);
    const overdueTeachers = overdue.filter((d) => d.kind === 'teacher').length;
    const recent = $('#usageRecent');
    recent.innerHTML = `<strong>目前回報率 ${usagePct(total - overdue.length, total)}</strong>
      <span>近 ${data.thresholds.staleHours} 小時：${total - overdue.length}／${total} 台；目前很久沒回報 ${overdue.length} 台${overdueTeachers ? `（含 ${overdueTeachers} 台教師機）` : ''}。</span>
      ${overdue.length ? '<a href="#staleList">查看逾期名單</a>' : ''}`;
    const n = (key) => data.devices.filter((d) => last.get(d) >= starts[key]).length;
    const available = (key) => through >= starts[key];
    for (const [key, label] of USAGE_PERIODS) {
      const button = $(`#usage-${key}`);
      button.setAttribute('aria-pressed', String(key === usagePeriod));
      button.textContent = `${label} ${available(key) ? usagePct(n(key), total) : '—'}`;
    }
    const key = usagePeriod, start = starts[key], label = USAGE_PERIODS.find(([k]) => k === key)[1];
    if (!available(key)) {
      $('#usageSummary').textContent = `${label}（${usageDate.format(start)} 起）：目前的資料快照還未更新到這個期間。`;
      $('#usageCarts').innerHTML = '';
      return;
    }
    const used = n(key);
    $('#usageSummary').innerHTML = `<strong class="usage-rate">${usagePct(used, total)}</strong>
      <div><b>${label}累計：${usageDate.format(start)} 起</b><br>${used} 台在期間內曾回報・${total - used} 台未觀察到回報・共 ${total} 台</div>
      <progress max="${Math.max(1, total)}" value="${used}" aria-label="${label}有回報的台數"></progress>`;
    $('#usageCarts').innerHTML = carts.map(([cart, list], i) => {
      const reported = list.filter((d) => last.get(d) >= start);
      const missing = list.filter((d) => last.get(d) < start);
      const slots = (items) => items.map((d) => `<button class="stale-item" data-id="${esc(d.id)}" type="button">${esc(d.slot == null ? d.name : slotNo(d) + ' 號')}${d.kind === 'teacher' ? '（教師機）' : ''}${isStale(d) ? '<small class="usage-overdue">目前很久沒回報</small>' : ''}<small>${Number.isFinite(last.get(d)) ? '最後回報：' + when(new Date(last.get(d)).toISOString()) : '無回報紀錄'}</small></button>`).join('');
      const overdueInCart = list.filter(isStale).length;
      return `<details class="cart usage-cart" data-usage-cart="${i}"${usageOpen.has(cart) ? ' open' : ''}>
        <summary><strong>${esc(cart)}</strong><span>${usagePct(reported.length, list.length)}・${reported.length}／${list.length} 台曾回報${overdueInCart ? `・<b class="usage-overdue">目前逾期 ${overdueInCart} 台</b>` : ''}</span></summary>
        <div class="usage-details"><b>未觀察到回報（${missing.length} 台）</b>${missing.length ? `<div class="stale-items">${slots(missing)}</div>` : '<p>本期間每台都有回報。</p>'}
        <b>期間內曾回報（${reported.length} 台）</b>${reported.length ? `<div class="stale-items">${slots(reported)}</div>` : '<p>本期間尚未觀察到回報。</p>'}</div>
      </details>`;
    }).join('');
    $('#usageCarts').querySelectorAll('details').forEach((details) => {
      details.addEventListener('toggle', () => {
        const cart = carts[Number(details.dataset.usageCart)][0];
        if (details.open) usageOpen.add(cart);
        else usageOpen.delete(cart);
      });
    });
  }

  $('#usagePeriods').addEventListener('click', (e) => {
    const key = e.target.closest('button')?.dataset.period;
    if (!USAGE_PERIODS.some(([k]) => k === key) || key === usagePeriod) return;
    usagePeriod = key;
    renderUsage();
  });

  function render() {
    applyConfig(); renderStatus(); renderTiles(); renderTodo(); renderCarts(); renderStale(); renderUsage();
  }

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-id]');
    if (t && !e.target.closest('[data-done]')) openDetail(t.dataset.id);
  });
  document.addEventListener('change', (e) => {
    const id = e.target.dataset?.done; if (!id) return;
    const d = data.devices.find((x) => x.id === id);
    if (e.target.checked) done[doneKey(d)] = Date.now(); else delete done[doneKey(d)];
    save(DONE_KEY, done); renderTodo();
  });
  $('#detail').addEventListener('click', (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });
  $('#showTeacher').checked = pref.showTeacher;
  $('#hideDone').checked = pref.hideDone;
  $('#showTeacher').addEventListener('change', (e) => { pref.showTeacher = e.target.checked; save(PREF_KEY, pref); renderTodo(); });
  $('#hideDone').addEventListener('change', (e) => { pref.hideDone = e.target.checked; save(PREF_KEY, pref); renderTodo(); });
  $('#reload').addEventListener('click', () => { fetchData().then((ok) => toast(ok ? '已重新讀取資料' : '讀取失敗，請稍後再試')); });
  $('#copyList').addEventListener('click', async () => {
    if (!data) { toast('資料還在讀取，請稍候再試'); return; }
    const groups = todoGroups();
    const items = Object.values(groups).flat().filter((d) => !isDone(d));
    const lines = TODO_GROUPS.map(({ key, title }) => {
      const devices = groups[key].filter((d) => !isDone(d));
      return [`${title}（${devices.length} 台）`, ...devices.map((d) => key === 'stale'
        ? `・${where(d)}：${reportAge(d)}${d.battery == null ? '' : `（上次電量 ${d.battery}%）`}`
        : `・${where(d)}：${d.battery ?? '?'}%（${d.flags.filter((f) => FLAG[f]).map((f) => FLAG[f].t).join('、')}）`)].join('\n');
    });
    const text = items.length ? [`iPad 待檢查（${when(data.generatedAt)}）`, ...lines].join('\n\n') : '目前沒有待檢查的平板';
    try { await navigator.clipboard.writeText(text); toast(`已複製 ${items.length} 台的清單，可以貼到 LINE`); } catch { toast('複製失敗，請手動選取'); }
  });

  // ── 列印巡車單 ──────────────────────────────────────────
  // 黑白印表機也看得懂：除了顏色，每格再用一個字標問題（危／低／夜／續／久）
  const MARK = { critical: '危', low: '低', night: '夜', persist: '續', stale: '久' };
  const isProblem = (d) => !d.flags.includes('stale') && d.flags.some((f) => PROBLEM.includes(f));
  const marks = (d) => (d.flags.includes('stale') ? ['stale'] : d.flags.filter((f) => MARK[f])).map((f) => MARK[f]).join('');
  const cartIndex = (label) => { const i = (data.carts || []).indexOf(label); return i < 0 ? 999 : i; };

  function cartGroups() {
    const groups = new Map();
    for (const d of data.devices) {
      if (!groups.has(d.cartLabel)) groups.set(d.cartLabel, []);
      groups.get(d.cartLabel).push(d);
    }
    return [...groups.keys()]
      .sort((a, b) => cartIndex(a) - cartIndex(b))
      .map((k) => [k, groups.get(k).sort((a, b) => (a.slot ?? 999) - (b.slot ?? 999) || a.name.localeCompare(b.name))]);
  }

  function buildPrintSheet() {
    if (!data) return;
    const th = data.thresholds;
    const school = (data.school && data.school.shortName) || '';
    const now = new Date().toLocaleString('zh-TW', { hour12: false, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    const groups = todoGroups();
    groups.attention.sort((a, b) => cartIndex(a.cartLabel) - cartIndex(b.cartLabel) || (a.slot ?? 999) - (b.slot ?? 999));
    const todoCount = groups.attention.length + groups.stale.length;
    const legend = `<div class="ps-legend">
      <span><i class="ps-ok"></i>${th.low}% 以上</span><span><i class="ps-low"></i>${th.critical}–${th.low - 1}%</span>
      <span><i class="ps-crit"></i>低於 ${th.critical}%</span><span><i class="ps-stale"></i>${staleDays()} 天以上沒回報</span>
      <span class="ps-key">粗框＋□＝要檢查　危＝低於 ${th.critical}%　低＝低於 ${th.low}%　夜＝半夜沒充飽　續＝連續低電量　久＝很久沒回報</span></div>`;
    const printGroups = TODO_GROUPS.map(({ key, title, empty }) => {
      const stale = key === 'stale';
      const devices = groups[key];
      const rows = devices.map((d) => `<tr>
        <td class="ps-where">${esc(d.cartLabel)}<b>${slotNo(d)} 號</b></td>
        <td class="ps-num">${d.battery == null ? '—' : `${d.battery}%${stale ? '（舊）' : ''}`}</td>
        <td>${stale ? FLAG.stale.t : d.flags.filter((f) => FLAG[f]).map((f) => FLAG[f].t).join('、')}</td>
        <td class="ps-small">${esc(d.name)}<br>${d.reportedAt ? `${when(d.reportedAt)} 回報` : '從未回報'}</td>
        <td class="ps-checks">${stale ? '□ 已開機　□ 已連 Wi-Fi<br>□ 其他：＿＿＿＿' : '□ 換線後會充　□ 換一格會充<br>□ 平板充電孔　□ 其他：＿＿＿＿'}</td></tr>`).join('');
      return `<h3>${title}（${devices.length} 台）</h3>${devices.length
        ? `<table class="ps-table"><thead><tr><th>車／號碼</th><th>電量</th><th>問題</th><th>裝置名稱／回報時間</th><th>現場檢查結果</th></tr></thead><tbody>${rows}</tbody></table>`
        : `<p class="ps-empty">${empty}</p>`}`;
    }).join('');
    const carts = cartGroups().map(([label, list]) => {
      const bad = list.filter(isProblem).length;
      const stale = list.filter((d) => d.flags.includes('stale')).length;
      const cells = list.map((d) => {
        let cls;
        if (d.flags.includes('stale')) cls = 'stale';
        else if (d.flags.includes('critical')) cls = 'crit';
        else if ((d.battery ?? 0) < th.low) cls = 'low';
        else cls = 'ok';
        if (isProblem(d)) cls += ' flag';
        return `<div class="ps-slot ${cls}"><span class="n">${slotNo(d)}</span><span class="v">${d.battery ?? '?'}%</span><span class="m">${marks(d) || '&nbsp;'}</span>${isProblem(d) ? '<span class="box">□</span>' : ''}</div>`;
      }).join('');
      return `<section class="ps-cart"><h3>${esc(label)}<small>${list.length} 台${bad ? `・要檢查 ${bad} 台` : (stale ? '' : '・正常')}${stale ? `・沒回報 ${stale} 台` : ''}</small></h3><div class="ps-grid">${cells}</div></section>`;
    }).join('');
    $('#printSheet').innerHTML = `
      <header class="ps-head"><h1>🔌 iPad 充電車巡車單</h1>
        <p>${esc(school)}・資料時間 ${when(data.generatedAt)}・列印時間 ${now}・巡檢 ${todoCount} 台${pref.showTeacher ? '（含教師機）' : '（不含教師機）'}</p></header>
      ${legend}
      <h2>一、今天要去檢查的平板（${todoCount} 台）</h2>
      ${printGroups}
      <h2 class="ps-break">二、各充電車格子圖（號碼＝平板編號）</h2>
      ${legend}
      <div class="ps-carts">${carts}</div>
      <p class="ps-foot">印出後電量仍會變動，以現場平板右上角的電量為準；修好的平板當晚充飽後，網頁上的標記會自動消失。</p>`;
  }

  $('#printSheetBtn').addEventListener('click', () => {
    if (!data) { toast('資料還在讀取，請稍候再試'); return; }
    buildPrintSheet();
    window.print();
  });
  window.addEventListener('beforeprint', buildPrintSheet); // 直接按 Ctrl+P 也印巡車單

  // ── 新版本通知 ──────────────────────────────────────────
  // 用 version.json 當「閘門」：版本號真的不一樣才提示，避免假更新一直跳。
  const isLocal = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
  const RELOAD_KEY = 'ipadBatt.reloadedFor';
  let swReg = null;
  let newVersion = null;
  let wantReload = false;

  function showUpdate(ver) {
    newVersion = ver;
    $('#updateVer').textContent = `v${ver}`;
    $('#updateBar').hidden = false;
  }

  async function checkVersion() {
    try {
      const res = await fetch(`version.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!res.ok) return;
      const { version } = await res.json();
      if (!version || version === APP_VERSION) {
        sessionStorage.removeItem(RELOAD_KEY);
        return;
      }
      if (swReg) swReg.update().catch(() => {}); // 順便請瀏覽器去抓新的 Service Worker
      showUpdate(version);
    } catch { /* 斷線時略過 */ }
  }

  function applyUpdate() {
    $('#updateBar').hidden = true;
    const waiting = swReg && swReg.waiting;
    // 同一個版本已經重新整理過還是舊的（網頁快取還沒過期）：改用帶版本號的網址強制拿新頁
    const already = sessionStorage.getItem(RELOAD_KEY) === newVersion;
    sessionStorage.setItem(RELOAD_KEY, newVersion || '');
    if (waiting && !already) {
      wantReload = true;
      waiting.postMessage({ type: 'SKIP_WAITING' });
      setTimeout(() => location.reload(), 3000); // 保險：新 Service Worker 沒接手也照樣重新整理
    } else if (already) {
      location.replace(`${location.pathname}?v=${encodeURIComponent(newVersion)}`);
    } else {
      location.reload();
    }
  }

  $('#updateNow').addEventListener('click', applyUpdate);
  $('#updateLater').addEventListener('click', () => { $('#updateBar').hidden = true; });

  if ('serviceWorker' in navigator) {
    if (isLocal) {
      // 本機開發不用 Service Worker，避免快取擋住修改
      navigator.serviceWorker.getRegistrations().then((rs) => rs.forEach((r) => r.unregister()));
    } else {
      navigator.serviceWorker.addEventListener('controllerchange', () => { if (wantReload) location.reload(); });
      navigator.serviceWorker.register('sw.js').then((reg) => {
        swReg = reg;
        reg.addEventListener('updatefound', () => {
          const nw = reg.installing;
          if (!nw) return;
          nw.addEventListener('statechange', () => {
            // 已經有舊版在控制畫面、新版裝好在等待 → 再用 version.json 確認真的換版
            if (nw.state === 'installed' && navigator.serviceWorker.controller) checkVersion();
          });
        });
      }).catch(() => {});
    }
  }

  fetchData();
  checkVersion();
  setInterval(fetchData, REFRESH_MS);
  setInterval(checkVersion, REFRESH_MS);
  setInterval(() => data && renderStatus(), 60 * 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { fetchData(); checkVersion(); } });
})();
