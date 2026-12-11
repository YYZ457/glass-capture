'use strict';
/* 整片扫描页（后端：transport.py _scan / _scan_send，scan.py）。
 * 一片玻璃 = 一张 16384 × 几万~几十万行的长图，放在电脑 D 盘，从不整张读进浏览器：
 *   左边：8×8 池化缩略图（最暗 / 平均 / 最亮），整片一眼看完，点哪里右边就放大哪里；
 *   右边：从磁盘按行读回的原始像素（最近邻放大，不插值），下面是候选列表，点一行跳过去。
 * 依赖 app.js 的全局：$ el api post act ask toast latest loadImg fitCanvas cssVar store recall uiReady。 */
const FACTOR = 8;
const scanView = {list: [], name: '', info: null, kind: 'min', ov: null, cands: null, top: [], sel: -1,
  cx: null, cy: null, zoom: 1024, roi: null, roiReq: '', roiPx: null, hover: null, detect: {}, phaseSeen: '', stopSent: '', loading: false,
  calib: null, calibJob: {}, active: null};

function scanShowPane(id) {
  document.querySelectorAll('.run-tab').forEach(b => b.classList.toggle('active', b.dataset.runpane === id));
  document.querySelectorAll('.run-pane').forEach(p => p.classList.toggle('active', p.id === id));
  store('sg-run-pane', id);
  if (id === 'scan-pane') requestAnimationFrame(scanDraw);
}
window.scanShowPane = scanShowPane;

const fmtMB = n => n >= 1e9 ? (n / 1e9).toFixed(2) + ' GB' : (n / 1e6).toFixed(0) + ' MB';
function lineUm(rate = scanRate()) {   // 扫描方向每行走多少 µm：手填的传送速度优先，否则用当前标定量出的台速
  const v = Number($('scan-speed').value) || scanView.active?.speed_mm_s || 0;
  return v > 0 && rate ? v * 1000 / rate : (scanView.active && !$('scan-speed').value ? scanView.active.um_per_row : null);
}
/* 当前标定用到这一片上：每像素 / 每行 µm、相机倾斜。物理坐标 X = i·px·cosβ，Y = r·dy + i·px·sinβ（mm 时 ÷1000） */
function scanGeom() {
  const a = scanView.active; if (!a) return null;
  const dy = lineUm(scanView.info?.line_rate || scanRate()) || a.um_per_row, b = (a.camera_tilt_deg || 0) * Math.PI / 180;
  return {px: a.um_per_px, dy, cos: Math.cos(b), sin: Math.sin(b), A: dy / a.um_per_px};
}
const squareOn = () => $('scan-square').checked && !!scanGeom();
function scanRate() { const s = latest; return s.camera?.params?.LineRate?.value || s.checks?.card?.LineRateHz || 0; }

/* ---------- 状态 → 界面（app.js 每次轮询调用） ---------- */
function scanUpdate(s, ready) {
  const sc = s.scan || {}, job = s.job, running = s.busy && job?.status === 'running';
  const scanJob = running && ['scan', 'scan_fetch'].includes(job.action);
  const phase = sc.phase || '';
  const label = {recording: '录制中', sending: '传输中', saving_sd: '写 SD 卡', pending: '板上待传', done: '已完成', error: '失败', discarded: '已丢弃'}[phase] || '未开始';
  $('scan-badge').textContent = label;
  $('scan-badge').className = 'tag' + (phase === 'error' ? ' bad' : phase === 'pending' ? ' warn' : ['recording', 'sending', 'saving_sd'].includes(phase) ? ' ok' : '');
  $('scan-start').disabled = !ready || !!(s.busy);
  $('scan-storage').disabled = $('scan-seconds').disabled = !!s.busy;
  const stopKey = phase + (job?.started || '');
  $('scan-stop').disabled = !scanJob || scanView.stopSent === stopKey;
  $('scan-stop').textContent = phase === 'recording' ? '停止（玻璃已过）' : phase === 'sending' ? '中断传输' : '停止';
  // 板上待传
  const pending = phase === 'pending' && !!sc.board_path && !scanJob;
  $('scan-pending').hidden = !pending;
  if (pending) $('scan-pending-text').textContent = `板上内存里还有 ${sc.name}（${sc.width} × ${sc.height}，${fmtMB(sc.bytes)}）没传走${sc.error ? '：' + sc.error.slice(0, 160) : '。'}`;
  $('scan-refetch').disabled = $('scan-discard').disabled = !ready;
  // 提示：带宽、能录多久
  const rate = scanRate(), width = s.checks?.card?.CameraWidth || 16384, mbps = rate ? width * rate / 1e6 : 0;
  const um = lineUm();
  $('scan-hint').textContent = !rate ? '行频未知：先在「采集」页读取相机参数。'
    : `当前 ${width} × ${Math.round(rate)} Hz ≈ ${mbps.toFixed(0)} MB/s；板上内存约 3 GB，最多录约 ${(3000 / mbps).toFixed(0)} 秒`
      + (um ? `（≈ ${(3000 / mbps * um * rate / 1000).toFixed(0)} mm 玻璃，每行 ${um.toFixed(2)} µm）` : '') + '。'
      + ($('scan-storage').value === 'pc' && !s.net?.pc_ip ? '\n传到电脑要先在 设置 → 网络 配好网口。' : '');
  // 顶部数字
  const res = s.stream?.result, ended = s.stream?.ended;
  if (phase === 'recording') {
    const lines = res?.sequence ? Number(res.received_line_start) + Number(res.height) : 0;
    $('scan-k1-label').textContent = '已录';
    $('scan-k1').textContent = lines ? `${lines.toLocaleString()} 行` : '等第一块…';
    $('scan-k1-sub').textContent = lines ? `${fmtMB(lines * width)}${um ? ` · ≈ ${(lines * um / 1000).toFixed(0)} mm` : ''}${sc.max_seconds ? ` · 上限约 ${sc.max_seconds} 秒` : ''}` : '';
  } else if (phase === 'sending') {
    const r = sc.recv || {};
    $('scan-k1-label').textContent = '传到电脑';
    $('scan-k1').textContent = r.height ? `${Math.round(100 * r.lines / r.height)} %` : '连接中…';
    $('scan-k1-sub').textContent = r.height ? `${r.lines.toLocaleString()} / ${r.height.toLocaleString()} 行 · ${r.mbps} MB/s` : '';
  } else if (sc.height) {
    $('scan-k1-label').textContent = phase === 'done' ? '已录完' : '已录';
    $('scan-k1').textContent = `${Number(sc.height).toLocaleString()} 行`;
    $('scan-k1-sub').textContent = `${fmtMB(sc.bytes)}${sc.elapsed_ms ? ` · ${(sc.elapsed_ms / 1000).toFixed(1)} s` : ''}${um ? ` · ≈ ${(sc.height * um / 1000).toFixed(0)} mm` : ''}`;
  }
  // 报告
  let report = '';
  if (phase === 'recording') report = '正在录进板上内存：现在让玻璃匀速通过相机，整片完全离开视场后点「停止（玻璃已过）」。块号跳变或队列满会立即停机报错，不会留下残缺图。';
  else if (phase === 'sending') report = '分块经网口传到电脑（每块 CRC32 + 块号检查），边收边写 D 盘，不占电脑内存。传完才从板上删除。';
  else if (phase === 'saving_sd') report = '正在写 SD 卡并 sync，请勿断电。';
  else if (phase === 'done') report = (sc.local_path ? `已存到电脑：${sc.local_path}` : sc.sd_name ? `已存 SD 卡：${sc.sd_name}（断电拔卡后拷到 ${s.scan_dir}，点「刷新」）` : '')
    + (sc.limit_reached ? '\n注意：录满板上内存上限后自动停止，玻璃末尾可能没录到；行频降一点或玻璃短一点。' : '')
    + (ended && Number(ended.queue_peak) >= 3 ? `\n队列峰值 ${ended.queue_peak}/4：处理线程接近跟不上。` : '');
  else if (phase === 'error') report = '扫描失败：' + (sc.error || job?.message || '');
  else if (!scanView.list.length) report = '还没有扫描。右边选保存位置，点「开始扫描」。';
  if (changed('scan-report', report)) $('scan-report').textContent = report;
  // 完成后自动刷新列表并打开新的那一片
  const seenKey = phase + (sc.name || '');
  if (seenKey !== scanView.phaseSeen) {
    scanView.phaseSeen = seenKey;
    if (phase === 'done' && sc.local_path) scanLoadList(sc.name);
  }
}
window.scanUpdate = scanUpdate;

/* ---------- 扫描列表、缩略图、候选 ---------- */
async function scanLoadList(select) {
  try {
    const r = await api('scans'); scanView.list = r.scans; scanView.detect = r.detect || {};
    scanView.calibJob = r.calib || {}; scanView.active = r.calib_active || null;
    if (changed('scan-list', r.scans.map(x => x.name))) {
      $('scan-list').replaceChildren(...(r.scans.length ? r.scans.map(x => new Option(`${x.name.slice(6)} · ${x.height ? x.height.toLocaleString() + ' 行' : ''} · ${fmtMB(x.bytes)}`, x.name)) : [new Option('还没有扫描', '')]));
    }
    const name = select || scanView.name || r.scans[0]?.name || '';
    if (name && name !== scanView.name) await scanOpen(name);
    else if (name) $('scan-list').value = name;
    scanDetectShow(); scanCalibShow();
  } catch (e) { toast(e.message, true); }
}
async function scanOpen(name) {
  scanView.name = name; $('scan-list').value = name;
  scanView.info = scanView.list.find(x => x.name === name) || null;
  scanView.ov = null; scanView.cands = null; scanView.top = []; scanView.sel = -1; scanView.roi = null; scanView.roiReq = ''; scanView.cx = scanView.cy = null;
  $('scan-empty').textContent = '载入缩略图…'; $('scan-empty').hidden = false;
  try {
    scanView.ov = await loadImg(`/api/scan/overview?name=${encodeURIComponent(name)}&kind=${scanView.kind}`);
    $('scan-empty').hidden = true;
  } catch (e) { $('scan-empty').textContent = '缩略图读取失败（文件不完整？）'; }
  const info = scanView.info || {};
  const W = info.width || (scanView.ov ? scanView.ov.width * FACTOR : 16384), H = info.height || (scanView.ov ? scanView.ov.height * FACTOR : 0);
  scanView.W = W; scanView.H = H;
  $('scan-size').textContent = H ? `${W} × ${H.toLocaleString()}` : '—';
  const um = lineUm();
  $('scan-size-sub').textContent = info.line_rate ? `行频 ${Math.round(info.line_rate)} Hz${um ? ` · 长 ≈ ${(H * um / 1000).toFixed(0)} mm` : ''}` : '';
  scanView.cx = W / 2; scanView.cy = Math.min(H / 2, 1024);
  await scanLoadCands();
  await scanLoadCalib();
  scanDraw(); scanRoiRefresh();
}
async function scanLoadCands() {
  scanView.cands = null; scanView.top = [];
  try {
    const r = await api('scan/candidates?name=' + encodeURIComponent(scanView.name));
    if (r.count !== null && r.candidates) {
      scanView.cands = r;
      scanView.top = [...r.candidates].sort((a, b) => b.area - a.area).slice(0, 300);
    }
  } catch { /* 没有结果 */ }
  const c = scanView.cands;
  $('scan-count').textContent = c ? c.count.toLocaleString() : '—';
  $('scan-count-sub').textContent = c ? `阈值 ${c.params.threshold} · 最小面积 ${c.params.min_area}${c.truncated_blocks.length ? ` · ${c.truncated_blocks.length} 块被截断` : ''}` : '未检测';
  $('scan-cand-note').textContent = c ? (c.truncated_blocks.length ? `有 ${c.truncated_blocks.length} 块候选超过上限被截断（结果不完整）` : '') : '点右边「检测这一片」';
  $('scan-cand-rows').replaceChildren(...scanView.top.map((d, i) => {
    const tr = el('tr'); tr.dataset.i = i;
    for (const v of [i + 1, d.x0, d.y0, `${d.x1 - d.x0} × ${d.y1 - d.y0}`, d.area, d.peak]) tr.append(el('td', '', String(v)));
    tr.onclick = () => scanPick(i); return tr;
  }));
}
function scanPick(i) {
  const d = scanView.top[i]; if (!d) return;
  scanView.sel = i;
  document.querySelectorAll('#scan-cand-rows tr').forEach(tr => tr.classList.toggle('sel', Number(tr.dataset.i) === i));
  const span = Math.max(d.x1 - d.x0, d.y1 - d.y0);
  if (span * 4 > scanView.zoom) { const z = [256, 512, 1024, 2048, 4096].find(v => v >= span * 4) || 4096; scanView.zoom = z; $('scan-zoom').value = String(z); }
  scanView.cx = (d.x0 + d.x1) / 2; scanView.cy = (d.y0 + d.y1) / 2;
  scanDraw(); scanRoiRefresh();
}

/* ---------- 原始像素局部 ---------- */
function roiShape() {
  const c = $('scan-roi'), aspect = c.clientHeight && c.clientWidth ? c.clientHeight / c.clientWidth : .5;
  const g = squareOn() ? scanGeom() : null;   // 方像素显示时，同样画面要读更多行
  const w = Math.min(scanView.zoom, scanView.W || 16384), h = Math.max(16, Math.min(2048, Math.round(w * aspect / (g ? g.A : 1)), scanView.H || 2048));
  const x0 = Math.max(0, Math.min(Math.round(scanView.cx - w / 2), (scanView.W || w) - w));
  const y0 = Math.max(0, Math.min(Math.round(scanView.cy - h / 2), (scanView.H || h) - h));
  return {x0, y0, w, h};
}
let roiTimer = 0;
function scanRoiRefresh() {
  clearTimeout(roiTimer);
  roiTimer = setTimeout(async () => {
    if (!scanView.name || !scanView.H) return;
    const r = roiShape(), key = `${scanView.name}/${r.x0}/${r.y0}/${r.w}/${r.h}`;   // 同一块像素换显示方式不用重读
    if (key === scanView.roiReq) return;
    scanView.roiReq = key;
    try {
      const img = await loadImg(`/api/scan/roi?name=${encodeURIComponent(scanView.name)}&x0=${r.x0}&y0=${r.y0}&w=${r.w}&h=${r.h}`);
      if (key !== scanView.roiReq) return;
      const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
      const cx = c.getContext('2d', {willReadFrequently: true}); cx.drawImage(img, 0, 0);
      scanView.roi = img; scanView.roiPx = {r, data: cx.getImageData(0, 0, img.width, img.height).data};
      scanDraw();
    } catch (e) { scanView.roiReq = ''; }
  }, 60);
}

/* ---------- 绘制 ---------- */
function ovLayout(w, h) {   // 缩略图在画布里居中、等比
  const ov = scanView.ov; if (!ov) return null;
  const s = Math.min(w / ov.width, h / ov.height), dw = ov.width * s, dh = ov.height * s;
  return {s, ox: (w - dw) / 2, oy: 0, dw, dh, k: s / FACTOR};   // 顶部对齐：玻璃前沿在上；k：原图像素 → 画布像素
}
/* 原图局部 → 画布。不校正：等比放大。校正：横向 ×cosβ，纵向 ×(每行µm/每像素µm)，再按 sinβ 错切，屏幕上就是真实形状。 */
function roiMap(w, h, r) {
  const g = squareOn() ? scanGeom() : null;
  if (!g) {
    const s = Math.min(w / r.w, h / r.h);
    return {s, g: null, t: [s, 0, 0, s, 0, 0], fwd: (x, y) => [x * s, y * s], inv: (X, Y) => [X / s, Y / s]};
  }
  const W = r.w * g.cos, H = r.h * g.A + r.w * Math.abs(g.sin), s = Math.min(w / W, h / H);
  const oy = g.sin < 0 ? -r.w * g.sin * s : 0;
  const t = [s * g.cos, s * g.sin, 0, s * g.A, 0, oy];
  return {s, g, t, fwd: (x, y) => [t[0] * x, t[1] * x + t[3] * y + oy],
    inv: (X, Y) => { const x = X / t[0]; return [x, (Y - oy - t[1] * x) / t[3]]; }};
}
function scanDraw() {
  if (!$('scan-pane').classList.contains('active')) return;
  let fit = fitCanvas($('scan-ov'));
  if (fit && scanView.ov) {
    const {ctx, w, h} = fit, L = ovLayout(w, h);
    ctx.imageSmoothingEnabled = true; ctx.drawImage(scanView.ov, L.ox, L.oy, L.dw, L.dh);
    if (scanView.cands) {   // 候选画橙圈（太多时抽样画，最多约 4000 个）
      ctx.strokeStyle = 'rgba(255,176,32,.85)'; ctx.lineWidth = 1;
      const list = scanView.cands.candidates, step = Math.max(1, Math.floor(list.length / 4000));
      for (let i = 0; i < list.length; i += step) { const d = list[i]; ctx.beginPath(); ctx.arc(L.ox + d.cx * L.k, L.oy + d.cy * L.k, 3, 0, 7); ctx.stroke(); }
    }
    if (scanView.calib?.lattice) {   // 认出的点阵点画绿点
      ctx.fillStyle = 'rgba(60,200,110,.9)';
      for (const [x, y] of scanView.calib.lattice) ctx.fillRect(L.ox + x * L.k - 1, L.oy + y * L.k - 1, 2.5, 2.5);
    }
    if (scanView.roiPx) {
      const r = scanView.roiPx.r; ctx.strokeStyle = '#4af'; ctx.lineWidth = 1.5;
      ctx.strokeRect(L.ox + r.x0 * L.k, L.oy + r.y0 * L.k, Math.max(3, r.w * L.k), Math.max(3, r.h * L.k));
    }
  }
  fit = fitCanvas($('scan-roi'));
  if (fit && scanView.roi) {
    const {ctx, w, h} = fit, r = scanView.roiPx.r, M = roiMap(w, h, r);
    ctx.imageSmoothingEnabled = false;
    const dpr = window.devicePixelRatio || 1;   // fitCanvas 设的是 dpr 缩放，这里乘上去，restore 后回到 dpr
    ctx.save(); ctx.setTransform(...M.t.map(v => v * dpr)); ctx.drawImage(scanView.roi, 0, 0); ctx.restore();
    const box = (x0, y0, x1, y1, pad) => {   // 原图坐标的框 → 画布上的四边形
      const q = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]].map(([x, y]) => M.fwd(x - r.x0, y - r.y0));
      ctx.beginPath(); q.forEach(([X, Y], i) => i ? ctx.lineTo(X, Y) : ctx.moveTo(X, Y)); ctx.closePath(); ctx.stroke();
    };
    const d = scanView.top[scanView.sel];
    if (d) { ctx.strokeStyle = '#ffb020'; ctx.lineWidth = 1.5; box(d.x0 - 1, d.y0 - 1, d.x1 + 1, d.y1 + 1); }
    if (scanView.cands && scanView.cands.candidates.length < 200000) {
      ctx.strokeStyle = 'rgba(255,176,32,.6)'; ctx.lineWidth = 1;
      for (const c of scanView.cands.candidates) if (c.x1 > r.x0 && c.x0 < r.x0 + r.w && c.y1 > r.y0 && c.y0 < r.y0 + r.h) box(c.x0, c.y0, c.x1, c.y1);
    }
    const s = M.s;
    $('scan-roi-pos').textContent = `x ${r.x0}–${r.x0 + r.w - 1} · y ${r.y0.toLocaleString()}–${(r.y0 + r.h - 1).toLocaleString()} · `
      + (M.g ? `方像素 · ${(s / M.g.px).toFixed(2)} 屏幕像素/µm` : s >= 1 ? s.toFixed(1) + ' 屏幕像素/像素' : (1 / s).toFixed(1) + ' 像素/屏幕像素');
  }
}

/* ---------- 检测 ---------- */
function scanDetectShow() {
  const d = scanView.detect || {}, mine = d.name === scanView.name, running = d.status === 'running';
  $('scan-detect').disabled = !scanView.name || running;
  $('scan-detect-stop').hidden = !running;
  $('scan-detect-state').textContent = running ? `检测中 ${d.name}：${Math.round(100 * d.done_rows / d.height)} %，已找到 ${d.count} 个`
    : !mine ? '' : d.status === 'done' ? `检测完成：${d.count} 个候选${d.truncated_blocks ? `，${d.truncated_blocks} 块被截断` : ''}。`
    : d.status === 'error' ? '检测失败：' + d.error : d.status === 'stopped' ? '检测已停止（没有保存结果）。' : '';
}
let detectTimer = 0;
async function scanDetectPoll() {
  clearTimeout(detectTimer);
  try {
    const r = await api('scans'); const prev = scanView.detect?.status; scanView.detect = r.detect || {};
    scanDetectShow();
    if (scanView.detect.status === 'running') detectTimer = setTimeout(scanDetectPoll, 700);
    else if (prev === 'running' && scanView.detect.name === scanView.name) { await scanLoadCands(); scanDraw(); }
  } catch { detectTimer = setTimeout(scanDetectPoll, 2000); }
}

/* ---------- 标定板自动标定（后端 calib.py） ---------- */
async function scanLoadCalib() {
  scanView.calib = null;
  try { const r = await api('scan/calib?name=' + encodeURIComponent(scanView.name)); if (!r.none) scanView.calib = r; } catch { /* 没有结果 */ }
  scanCalibShow();
}
const f3 = v => v == null ? '—' : Number(v).toFixed(3);
function scanCalibShow() {
  const j = scanView.calibJob || {}, running = ['running', 'fitting'].includes(j.status), mine = j.name === scanView.name;
  $('scan-calib').disabled = !scanView.name || running;
  $('scan-calib-stop').hidden = !running;
  $('scan-calib-state').textContent = running ? (j.status === 'fitting' ? `拟合点阵中（${j.dots} 个暗点）…` : `找点 ${j.name}：${j.height ? Math.round(100 * j.done_rows / j.height) : 0} %，${j.dots} 个暗点`)
    : !mine ? '' : j.status === 'error' ? '标定失败：' + j.error : j.status === 'stopped' ? '标定已停止。' : '';
  const c = scanView.calib;
  $('scan-calib-out').hidden = !c;
  if (c) {
    const rows = [
      ['横向', `${f3(c.um_per_px)} µm/像素`],
      ['纵向', `${f3(c.um_per_row)} µm/行（${f3(c.um_per_row_min)}–${f3(c.um_per_row_max)}）`],
      ['台速', c.speed_mm_s ? `${c.speed_mm_s.toFixed(2)} mm/s（行频 ${Math.round(c.line_rate)} Hz）` : '—（缺行频）'],
      ['相机倾斜', `${c.camera_tilt_deg.toFixed(2)}°`],
      ['标定板摆放', `${c.plate_angle_deg.toFixed(2)}°`],
      ['视场左/中/右', c.lens ? c.lens.um_per_px.map(f3).join(' / ') + ' µm/像素' : '—'],
      ['点阵', `${c.lattice_cols} 列 × ${c.lattice_rows} 排，用 ${c.dots_used} 点`],
      ['残差', `横向 ${c.rms_x_px.toFixed(1)} 像素，纵向 ${c.rms_y_rows.toFixed(1)} 行`],
    ];
    $('scan-calib-rows').replaceChildren(...rows.map(([k, v]) => { const tr = el('tr'); tr.append(el('th', '', k), el('td', '', v)); return tr; }));
    $('scan-calib-warn').replaceChildren(...(c.warnings || []).map(t => el('li', '', t)));
    $('scan-calib-use').disabled = scanView.active?.name === c.name && scanView.active?.at === c.at;
  }
  const a = scanView.active;
  $('scan-calib-active').textContent = a ? `当前标定：${a.name.slice(6)}（${f3(a.um_per_px)} µm/像素，台速 ${a.speed_mm_s ? a.speed_mm_s.toFixed(2) + ' mm/s' : '—'}）。换行频时按台速不变换算；台速变了要重标。`
    : '还没有设当前标定：长度换算用右上手填的传送速度。';
  $('scan-square').disabled = !a;
}
let calibTimer = 0;
async function scanCalibPoll() {
  clearTimeout(calibTimer);
  try {
    const r = await api('scans'); const prev = scanView.calibJob?.status;
    scanView.calibJob = r.calib || {}; scanView.active = r.calib_active || null;
    scanCalibShow();
    if (['running', 'fitting'].includes(scanView.calibJob.status)) calibTimer = setTimeout(scanCalibPoll, 800);
    else if (['running', 'fitting'].includes(prev) && scanView.calibJob.name === scanView.name) { await scanLoadCalib(); scanDraw(); }
  } catch { calibTimer = setTimeout(scanCalibPoll, 2000); }
}

/* ---------- 事件 ---------- */
document.querySelectorAll('.run-tab').forEach(b => b.onclick = () => scanShowPane(b.dataset.runpane));
scanShowPane(recall('sg-run-pane', 'scan-pane') === 'tput-pane' ? 'tput-pane' : 'scan-pane');
$('scan-storage').value = recall('sg-scan-storage', 'pc') === 'sd' ? 'sd' : 'pc';
$('scan-speed').value = recall('sg-scan-speed', '');
$('scan-storage').onchange = () => { store('sg-scan-storage', $('scan-storage').value); scanUpdate(latest, uiReady()); };
$('scan-speed').onchange = () => { store('sg-scan-speed', $('scan-speed').value); scanUpdate(latest, uiReady()); if (scanView.name) scanOpen(scanView.name); };
$('scan-start').onclick = () => act('scan', {seconds: Number($('scan-seconds').value), storage: $('scan-storage').value});
$('scan-stop').onclick = async () => {
  const s = latest, phase = s.scan?.phase;
  if (phase === 'sending' && !(await ask('中断传输？', '板上文件会保留，之后可以点「重新传输」。', '中断', true))) return;
  scanView.stopSent = phase + (s.job?.started || ''); scanUpdate(s, uiReady());
  post('interrupt');
};
$('scan-refetch').onclick = () => act('scan_fetch');
$('scan-discard').onclick = async () => { if (await ask('丢弃板上这片扫描？', '板上内存里的这张长图会被删除，不能恢复。', '丢弃', true)) act('scan_discard'); };
$('scan-reload').onclick = () => scanLoadList();
$('scan-list').onchange = () => { if ($('scan-list').value) scanOpen($('scan-list').value); };
$('scan-kind').querySelectorAll('button').forEach(b => b.onclick = async () => {
  scanView.kind = b.dataset.kind; $('scan-kind').querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
  if (!scanView.name) return;
  try { scanView.ov = await loadImg(`/api/scan/overview?name=${encodeURIComponent(scanView.name)}&kind=${scanView.kind}`); } catch { /* 留旧图 */ }
  scanDraw();
});
$('scan-zoom').onchange = () => { scanView.zoom = Number($('scan-zoom').value); scanRoiRefresh(); };
$('scan-ov').onclick = e => {
  const r = e.currentTarget.getBoundingClientRect(), L = ovLayout(r.width, r.height); if (!L) return;
  scanView.cx = (e.clientX - r.left - L.ox) / L.k; scanView.cy = (e.clientY - r.top - L.oy) / L.k; scanView.sel = -1;
  scanDraw(); scanRoiRefresh();
};
$('scan-roi').onwheel = e => {
  if (!scanView.roiPx) return; e.preventDefault();
  const r = scanView.roiPx.r, d = Math.sign(e.deltaY || e.deltaX);
  if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) scanView.cx = r.x0 + r.w / 2 + d * r.w / 4;
  else scanView.cy = r.y0 + r.h / 2 + d * r.h / 4;
  scanRoiRefresh();
};
$('scan-roi').onmousemove = e => {
  const p = scanView.roiPx; if (!p) return;
  const b = e.currentTarget.getBoundingClientRect(), M = roiMap(b.width, b.height, p.r);
  const [fx, fy] = M.inv(e.clientX - b.left, e.clientY - b.top), x = Math.floor(fx), y = Math.floor(fy);
  const g = scanGeom(), X = p.r.x0 + x, Y = p.r.y0 + y;
  const mm = g ? `  ≈ ${(X * g.px * g.cos / 1000).toFixed(3)} mm, ${((Y * g.dy + X * g.px * g.sin) / 1000).toFixed(3)} mm` : '';
  $('scan-readout').textContent = x >= 0 && y >= 0 && x < p.r.w && y < p.r.h ? `x ${X}  y ${Y.toLocaleString()}  灰度 ${p.data[(y * p.r.w + x) * 4]}${mm}` : '';
};
$('scan-roi').onmouseleave = () => { $('scan-readout').textContent = ''; };
$('scan-detect').onclick = async () => {
  const threshold = Math.round(Number($('scan-threshold').value)), min_area = Math.round(Number($('scan-minarea').value));
  if (!(threshold >= 1 && threshold <= 255) || !(min_area >= 1)) return toast('阈值 1–255，最小面积 ≥ 1。', true);
  try { await api('scan/detect', {name: scanView.name, threshold, min_area}); scanDetectPoll(); } catch (e) { toast(e.message, true); }
};
$('scan-detect-stop').onclick = async () => { try { await api('scan/detect_stop', {}); } catch (e) { toast(e.message, true); } };
$('scan-calib').onclick = async () => { try { await api('scan/calibrate', {name: scanView.name}); scanCalibPoll(); } catch (e) { toast(e.message, true); } };
$('scan-calib-stop').onclick = async () => { try { await api('scan/calib_stop', {}); } catch (e) { toast(e.message, true); } };
$('scan-calib-use').onclick = async () => {
  try { await api('scan/calib_use', {name: scanView.name}); await scanCalibPoll(); toast('已设为当前标定。'); scanRoiRefresh(); scanDraw(); } catch (e) { toast(e.message, true); }
};
$('scan-square').onchange = () => { scanView.roiReq = ''; scanRoiRefresh(); scanDraw(); };
document.querySelector('.mode[data-view="run"]').addEventListener('click', () => requestAnimationFrame(scanDraw));
if (window.ResizeObserver) new ResizeObserver(() => { scanDraw(); scanRoiRefresh(); }).observe($('scan-pane'));
document.addEventListener('workbench-ready', () => { scanLoadList(); scanDetectPoll(); scanCalibPoll(); });
