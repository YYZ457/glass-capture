'use strict';
/* 整片扫描页（后端：transport.py _scan / _scan_results / _scan_region，scan.py，板上接口见 docs/interfaces/I8_board_results.md）。
 * 默认流程：板上边录边检，原图（GB 级）留在板上；电脑只有检测结果、16 倍预览和缺陷小图，要看哪块原图再向板上请求。
 *   左边：整片预览（最暗 / 平均 / 最亮池化），颗粒按 板内 / 靠边 / 板外 着色；点一下看局部，拖动框选区域；
 *   右边：原始像素（电脑上有原图就读本地，否则经板上接口取那一块），下面是缺陷小图 / 列表，点一个跳过去。
 * 整张原图传到电脑（调试 / 论文对比）后，电脑端检测和标定板标定照旧可用。
 * 依赖 app.js 的全局：$ el api post act ask toast latest loadImg fitCanvas cssVar store recall uiReady changed。 */
const scanView = {list: [], name: '', info: null, kind: 'min', ov: null, factor: 8, parts: null, cands: null, top: [], sel: -1,
  cview: 'gallery', showOut: true, cx: null, cy: null, zoom: 1024, roi: null, roiReq: '', roiPx: null, box: null, drag: null,
  detect: {}, phaseSeen: '', stopSent: '', calib: null, calibJob: {}, active: null};
const GLASS_LABEL = {inside: '板内', near_edge: '靠边', outside: '板外', unknown: '—'};
const GLASS_COLOR = ['rgba(150,156,166,.75)', 'rgba(255,176,32,.95)', 'rgba(60,200,110,.95)'];   // 板外 / 靠边 / 板内（下标 = 板上 glass 字段）

function scanShowPane(id) {
  document.querySelectorAll('.run-tab').forEach(b => b.classList.toggle('active', b.dataset.runpane === id));
  document.querySelectorAll('.run-pane').forEach(p => p.classList.toggle('active', p.id === id));
  store('sg-run-pane', id);
  if (id === 'scan-pane') requestAnimationFrame(scanDraw);
}
window.scanShowPane = scanShowPane;

const fmtMB = n => n >= 1e9 ? (n / 1e9).toFixed(2) + ' GB' : (n / 1e6).toFixed(0) + ' MB';
const fmtN = n => n === undefined || n === null ? '—' : Number(n).toLocaleString();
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
/* 挡光面积（原图 像素 × 行）→ 等效直径 µm：d = 2·√(面积·px·dy/π)。没有标定时返回 null。 */
function diamUm(blocked) { const g = scanGeom(); return g && blocked > 0 ? 2 * Math.sqrt(blocked * g.px * g.dy / Math.PI) : null; }
function countsText(c) {
  if (!c) return ['—', ''];
  const main = `${fmtN(c.inside)} / ${fmtN(c.near_edge)} / ${fmtN(c.outside)}`;
  return [main, (c.unknown ? `${fmtN(c.unknown)} 颗没有玻璃范围 · ` : '') + (c.glass_final ? '整片收尾后的判断' : '流式临时判断')];
}

/* ---------- 状态 → 界面（app.js 每次轮询调用） ---------- */
function scanUpdate(s, ready) {
  const sc = s.scan || {}, job = s.job, running = s.busy && job?.status === 'running';
  const scanJob = running && ['scan', 'scan_fetch', 'scan_results', 'scan_region', 'scan_sd'].includes(job.action);
  const phase = sc.phase || '';
  const label = {recording: '录制中', fetching: '取结果', sending: '传输中', saving_sd: '写 SD 卡', pending: '板上待处理', done: '已完成', error: '失败', discarded: '已删除'}[phase] || '未开始';
  $('scan-badge').textContent = label;
  $('scan-badge').className = 'tag' + (phase === 'error' ? ' bad' : phase === 'pending' ? ' warn' : ['recording', 'sending', 'saving_sd', 'fetching'].includes(phase) ? ' ok' : '');
  $('scan-start').disabled = !ready || !!s.busy;
  $('scan-storage').disabled = $('scan-seconds').disabled = !!s.busy;
  const stopKey = phase + (job?.started || '');
  $('scan-stop').disabled = !scanJob || scanView.stopSent === stopKey;
  $('scan-stop').textContent = phase === 'recording' ? '停止（玻璃已过）' : ['sending', 'fetching'].includes(phase) || job?.action === 'scan_region' ? '中断传输' : '停止';
  // 板上原图
  const onBoard = !!sc.board_path && !scanJob;
  $('scan-board').hidden = !onBoard;
  if (onBoard) {
    const res = sc.has_results === false ? '这片录的时候没检测' : sc.results_saved ? '检测结果已存电脑 ✓' : '检测结果还没取回电脑';
    $('scan-board-text').textContent = `${sc.name}（${sc.width} × ${fmtN(sc.height)}，${fmtMB(sc.bytes)}）在板上内存里。${res}。`
      + (sc.error ? '\n上次出错：' + sc.error.slice(0, 160) : '') + (sc.note ? '\n' + sc.note : '');
  }
  const net = !!s.net?.pc_ip;
  $('scan-results').disabled = !ready || !net || sc.has_results === false;
  $('scan-results').textContent = sc.results_saved ? '重新取回结果' : '取回结果';
  $('scan-refetch').disabled = !ready || !net;
  $('scan-tosd').disabled = $('scan-discard').disabled = !ready;
  $('scan-region-save').disabled = !ready || !net || !scanView.box || !sc.board_path || sc.name !== scanView.name || !!scanView.info?.has_pgm;
  // 提示：带宽、能录多久
  const rate = scanRate(), width = s.checks?.card?.CameraWidth || 16384, mbps = rate ? width * rate / 1e6 : 0;
  const um = lineUm(), storage = $('scan-storage').value;
  $('scan-hint').textContent = !rate ? '行频未知：先在「采集」页读取相机参数。'
    : `当前 ${width} × ${Math.round(rate)} Hz ≈ ${mbps.toFixed(0)} MB/s；板上内存约 3 GB，最多录约 ${(2900 / mbps).toFixed(0)} 秒`
      + (um ? `（≈ ${(2900 / mbps * um * rate / 1000).toFixed(0)} mm 玻璃，每行 ${um.toFixed(2)} µm）` : '') + '。'
      + (storage === 'board' && !s.pl?.loaded ? '\nPL 还没加载：开始时会先自动加载。' : '')
      + (storage === 'board' && !net ? '\n网口没配：只能看到颗粒数；位置、预览、小图要配好网口再「取回结果」。' : '')
      + (storage === 'pc' && !net ? '\n整张传到电脑要先在 设置 → 网络 配好网口。' : '');
  // 顶部数字
  const res = s.stream?.result;
  if (phase === 'recording') {
    const lines = res?.sequence ? Number(res.received_line_start) + Number(res.height) : 0, lv = sc.live;
    $('scan-k1-label').textContent = '已录';
    $('scan-k1').textContent = lines ? `${lines.toLocaleString()} 行` : '等第一块…';
    $('scan-k1-sub').textContent = lines ? `${fmtMB(lines * width)}${um ? ` · ≈ ${(lines * um / 1000).toFixed(0)} mm` : ''}${sc.max_seconds ? ` · 上限约 ${sc.max_seconds} 秒` : ''}` : '';
    if (sc.storage === 'board') {
      $('scan-count').textContent = lv ? fmtN(lv.particles) : '—';
      $('scan-count-sub').textContent = lv ? `暗 ${fmtN(lv.dark)} · 亮 ${fmtN(lv.bright)}（边录边检）` : '边录边检';
      $('scan-glass').textContent = '录完再分';
    }
  } else if (['sending', 'fetching'].includes(phase)) {
    const r = sc.recv || {};
    $('scan-k1-label').textContent = phase === 'fetching' ? '取回结果' : '传到电脑';
    $('scan-k1').textContent = phase === 'fetching' ? '…' : r.height ? `${Math.round(100 * r.lines / r.height)} %` : '连接中…';
    $('scan-k1-sub').textContent = phase === 'fetching' ? (job?.message || '') : r.height ? `${r.lines.toLocaleString()} / ${r.height.toLocaleString()} 行 · ${r.mbps} MB/s` : '';
  } else if (sc.height && (!scanView.name || sc.name === scanView.name)) {
    $('scan-k1-label').textContent = phase === 'done' ? '已录完' : '已录';
    $('scan-k1').textContent = `${Number(sc.height).toLocaleString()} 行`;
    $('scan-k1-sub').textContent = `${fmtMB(sc.bytes)}${sc.elapsed_ms ? ` · ${(sc.elapsed_ms / 1000).toFixed(1)} s` : ''}${um ? ` · ≈ ${(sc.height * um / 1000).toFixed(0)} mm` : ''}`;
  }
  if (phase !== 'recording') scanCountsShow(sc);
  // 报告
  let report = '';
  if (phase === 'recording') report = sc.storage === 'board'
    ? '正在录进板上内存，PL 同时检测：让玻璃匀速通过相机，整片完全离开视场后点「停止（玻璃已过）」。块号跳变或队列满会立即停机报错，不会留下残缺结果。'
    : '正在录进板上内存（不检测）：让玻璃匀速通过相机，整片完全离开视场后点「停止（玻璃已过）」。';
  else if (phase === 'fetching') report = '正在经板上结果接口取回：检测汇总、颗粒表、16 倍预览、缺陷小图。原图不传。';
  else if (phase === 'sending') report = '整张原图分块经网口传到电脑（每块 CRC32 + 块号检查），边收边写 D 盘。传完才从板上删除。';
  else if (phase === 'saving_sd') report = '正在写 SD 卡并 sync，请勿断电。';
  else if (phase === 'done' || phase === 'pending') report = (sc.results ? `板上检测：${sc.results.particles?.toLocaleString?.() ?? sc.results.particles} 颗` + (sc.results.truncated_blocks ? `（${sc.results.truncated_blocks} 块颗粒太多被截断，结果不完整）` : '') + '。' : '')
    + (sc.local_path ? `\n整张原图已存电脑：${sc.local_path}` : sc.sd_name ? `\n原图已存 SD 卡：${sc.sd_name}（断电拔卡后拷到 ${s.scan_dir}，点「刷新」）` : sc.board_path ? '\n原图在板上：左边框选一块可以看原分辨率、存到电脑。' : '')
    + (sc.limit_reached ? '\n注意：录满板上内存上限后自动停止，玻璃末尾可能没录到；行频降一点或玻璃短一点。' : '')
    + (Number(s.stream?.ended?.queue_peak) >= 3 ? `\n队列峰值 ${s.stream.ended.queue_peak}/4：处理线程接近跟不上。` : '');
  else if (phase === 'error') report = '扫描失败：' + (sc.error || job?.message || '');
  else if (!scanView.list.length) report = '还没有扫描。点「开始扫描」：板上边录边检，录完几秒就出结果。';
  if (changed('scan-report', report)) $('scan-report').textContent = report;
  // 结果到了电脑（或整张原图传完）：刷新列表并打开这一片
  const seenKey = phase + (sc.name || '') + (sc.results_saved ? 'R' : '') + (sc.local_path || '');
  if (seenKey !== scanView.phaseSeen) {
    scanView.phaseSeen = seenKey;
    if (phase === 'done' && (sc.results_saved || sc.local_path)) scanLoadList(sc.name, true);
  }
}
window.scanUpdate = scanUpdate;

function scanCountsShow(sc) {
  const p = scanView.parts, mine = sc && sc.name === scanView.name;
  const summ = p?.summary || (mine ? sc.results : null);
  if (summ) {
    $('scan-count').textContent = fmtN(summ.particles);
    $('scan-count-sub').textContent = `暗 ${fmtN(summ.dark)} · 亮 ${fmtN(summ.bright)}` + (summ.truncated_blocks ? ` · ${summ.truncated_blocks} 块被截断` : '') + (p ? '' : ' · 位置要「取回结果」');
    const [main, sub] = countsText(summ);
    $('scan-glass').textContent = main; $('scan-glass-sub').textContent = sub;
  } else if (scanView.cands) {
    const c = scanView.cands;
    $('scan-count').textContent = fmtN(c.count);
    $('scan-count-sub').textContent = `电脑端第一版 · 阈值 ${c.params.threshold}${c.truncated_blocks.length ? ` · ${c.truncated_blocks.length} 块被截断` : ''}`;
    $('scan-glass').textContent = '—'; $('scan-glass-sub').textContent = '电脑端检测不分板内外';
  } else {
    $('scan-count').textContent = '—'; $('scan-count-sub').textContent = scanView.name ? '没有检测结果' : '';
    $('scan-glass').textContent = '—'; $('scan-glass-sub').textContent = '';
  }
}

/* ---------- 扫描列表、预览、颗粒 ---------- */
async function scanLoadList(select, reopen = false) {
  try {
    const r = await api('scans'); scanView.list = r.scans; scanView.detect = r.detect || {};
    scanView.calibJob = r.calib || {}; scanView.active = r.calib_active || null;
    if (changed('scan-list', r.scans.map(x => [x.name, x.has_pgm, x.has_result]))) {
      $('scan-list').replaceChildren(...(r.scans.length ? r.scans.map(x => new Option(`${x.name.slice(6)} · ${x.height ? x.height.toLocaleString() + ' 行' : ''}`
        + (x.has_result ? ` · ${fmtN(x.particles)} 颗` : '') + (x.has_pgm ? ` · 原图 ${fmtMB(x.bytes)}` : ' · 只有结果'), x.name)) : [new Option('还没有扫描', '')]));
    }
    const name = select || scanView.name || r.scans[0]?.name || '';
    if (name && (name !== scanView.name || reopen)) await scanOpen(name);
    else if (name) $('scan-list').value = name;
    scanDetectShow(); scanCalibShow();
  } catch (e) { toast(e.message, true); }
}
async function scanOpen(name) {
  scanView.name = name; $('scan-list').value = name;
  scanView.info = scanView.list.find(x => x.name === name) || null;
  Object.assign(scanView, {ov: null, parts: null, cands: null, top: [], sel: -1, roi: null, roiReq: '', roiPx: null, box: null, cx: null, cy: null});
  scanView.factor = scanView.info?.factor || 8;
  $('scan-ov-factor').textContent = scanView.info ? `（缩小 ${scanView.factor} 倍${scanView.info.has_pgm ? '，电脑上有原图' : '，板上算的'}）` : '';
  $('scan-empty').textContent = '载入预览…'; $('scan-empty').hidden = false;
  try {
    scanView.ov = await loadImg(`/api/scan/overview?name=${encodeURIComponent(name)}&kind=${scanView.kind}`);
    $('scan-empty').hidden = true;
  } catch (e) { $('scan-empty').textContent = '预览读取失败（文件不完整？）'; }
  const info = scanView.info || {};
  const W = info.width || (scanView.ov ? scanView.ov.width * scanView.factor : 16384), H = info.height || (scanView.ov ? scanView.ov.height * scanView.factor : 0);
  scanView.W = W; scanView.H = H;
  $('scan-size').textContent = H ? `${W} × ${H.toLocaleString()}` : '—';
  const um = lineUm();
  $('scan-size-sub').textContent = info.line_rate ? `行频 ${Math.round(info.line_rate)} Hz${um ? ` · 长 ≈ ${(H * um / 1000).toFixed(0)} mm` : ''}` : '';
  if (H && !['recording', 'sending', 'fetching'].includes(latest.scan?.phase)) {   // 打开以前的一片：显示它自己的行数
    $('scan-k1-label').textContent = '已录完'; $('scan-k1').textContent = `${H.toLocaleString()} 行`;
    $('scan-k1-sub').textContent = (info.has_pgm ? `原图在电脑上 · ${fmtMB(info.bytes)}` : '原图不在电脑上') + (um ? ` · ≈ ${(H * um / 1000).toFixed(0)} mm` : '');
  }
  scanView.cx = W / 2; scanView.cy = Math.min(H / 2, 1024);
  await scanLoadParts();
  await scanLoadCands();
  await scanLoadCalib();
  scanFillList(); scanCountsShow(latest.scan); scanDraw(); scanRoiRefresh();
}
async function scanLoadParts() {
  scanView.parts = null;
  if (!scanView.info?.has_result) return;
  try { const r = await api('scan/particles?name=' + encodeURIComponent(scanView.name)); if (r.count !== null) scanView.parts = r; } catch { /* 没有结果 */ }
}
async function scanLoadCands() {
  scanView.cands = null;
  if (!scanView.info?.has_pgm) return;
  try { const r = await api('scan/candidates?name=' + encodeURIComponent(scanView.name)); if (r.count !== null && r.candidates) scanView.cands = r; } catch { /* 没有结果 */ }
}
/* 下面的小图 / 列表：有板上结果用板上的（按挡光面积从大到小）；只有电脑端检测时用它（按面积）。 */
function scanFillList() {
  const p = scanView.parts, c = scanView.cands;
  if (p) scanView.top = p.top.map(d => ({...d, src: 'board'}));
  else if (c) scanView.top = [...c.candidates].sort((a, b) => b.area - a.area).slice(0, 300).map((d, i) => ({...d, id: i, src: 'pc', glass: 'unknown'}));
  else scanView.top = [];
  const onBoard = latest.scan?.board_path && latest.scan?.name === scanView.name;
  $('scan-cand-note').textContent = p ? `挡光面积前 ${p.top.length} 颗（共 ${fmtN(p.count)}）· 小图已存电脑 ${p.crops_cached} 颗${onBoard ? '，其余点开时向板上取' : ''}`
    : c ? `电脑端第一版检测，面积前 ${scanView.top.length} 个` : scanView.name ? '这片没有检测结果' : '';
  const showGallery = scanView.cview === 'gallery' && !!p;
  $('scan-gallery').hidden = !showGallery; $('scan-table').hidden = showGallery;
  if (showGallery) {
    $('scan-gallery').replaceChildren(...scanView.top.map((d, i) => {
      const tile = el('button', 'crop-tile g-' + d.glass); tile.type = 'button'; tile.dataset.i = i;
      const img = el('img'); img.loading = 'lazy'; img.alt = '#' + d.id; img.src = `/api/scan/crop?name=${encodeURIComponent(scanView.name)}&id=${d.id}`;
      img.onerror = () => { img.replaceWith(el('span', 'crop-missing', '无小图')); };
      const dm = diamUm(d.blocked_px);
      tile.append(img, el('small', '', `${GLASS_LABEL[d.glass]} · ${dm ? '≈' + dm.toFixed(0) + ' µm' : d.blocked_px.toFixed(0) + ' px²'}`));
      tile.title = `#${d.id}  x ${d.x0}–${d.x1}  y ${d.y0}–${d.y1}  挡光 ${d.blocked_px} 像素×行  峰值 ${d.peak}  ${d.polarity === 2 ? '偏亮' : '偏暗'}`;
      tile.onclick = () => scanPick(i); return tile;
    }));
  } else {
    $('scan-cand-rows').replaceChildren(...scanView.top.map((d, i) => {
      const tr = el('tr'); tr.dataset.i = i;
      const dm = diamUm(d.blocked_px);
      for (const v of [d.src === 'board' ? d.id : i + 1, d.x0, d.y0, `${d.x1 - d.x0} × ${d.y1 - d.y0}`, d.blocked_px !== undefined ? d.blocked_px.toFixed(0) : d.area,
        dm ? dm.toFixed(1) + ' µm' : '—', d.peak, GLASS_LABEL[d.glass] || '—']) tr.append(el('td', '', String(v)));
      tr.onclick = () => scanPick(i); return tr;
    }));
  }
}
function scanPick(i) {
  const d = scanView.top[i]; if (!d) return;
  scanView.sel = i; scanView.box = null;
  document.querySelectorAll('#scan-cand-rows tr, #scan-gallery .crop-tile').forEach(t => t.classList.toggle('sel', Number(t.dataset.i) === i));
  const span = Math.max(d.x1 - d.x0, d.y1 - d.y0);
  if (span * 4 > scanView.zoom) { const z = [256, 512, 1024, 2048, 4096].find(v => v >= span * 4) || 4096; scanView.zoom = z; $('scan-zoom').value = String(z); }
  scanView.cx = (d.x0 + d.x1) / 2; scanView.cy = (d.y0 + d.y1) / 2;
  scanDraw(); scanRoiRefresh();
}

/* ---------- 原始像素局部（点选：原分辨率；框选：整块，必要时按最暗池化缩小到画布大小） ---------- */
function roiShape() {
  const c = $('scan-roi'), dpr = window.devicePixelRatio || 1;
  if (scanView.box) {
    const b = scanView.box, w = b.x1 - b.x0, h = b.y1 - b.y0;
    const step = Math.max(1, Math.ceil(Math.max(w / Math.max(64, c.clientWidth * dpr), h / Math.max(64, c.clientHeight * dpr), w / 4096, h / 2048)));
    const W = Math.floor(w / step) * step, H = Math.floor(h / step) * step;
    return {x0: b.x0, y0: b.y0, w: Math.max(step, W), h: Math.max(step, H), step};
  }
  const aspect = c.clientHeight && c.clientWidth ? c.clientHeight / c.clientWidth : .5;
  const g = squareOn() ? scanGeom() : null;   // 方像素显示时，同样画面要读更多行
  const w = Math.min(scanView.zoom, scanView.W || 16384), h = Math.max(16, Math.min(2048, Math.round(w * aspect / (g ? g.A : 1)), scanView.H || 2048));
  const x0 = Math.max(0, Math.min(Math.round(scanView.cx - w / 2), (scanView.W || w) - w));
  const y0 = Math.max(0, Math.min(Math.round(scanView.cy - h / 2), (scanView.H || h) - h));
  return {x0, y0, w, h, step: 1};
}
let roiTimer = 0;
function scanRoiRefresh() {
  clearTimeout(roiTimer);
  roiTimer = setTimeout(async () => {
    if (!scanView.name || !scanView.H) return;
    const r = roiShape(), key = `${scanView.name}/${r.x0}/${r.y0}/${r.w}/${r.h}/${r.step}`;   // 同一块像素换显示方式不用重读
    if (key === scanView.roiReq) return;
    scanView.roiReq = key;
    $('scan-roi-label').textContent = scanView.info?.has_pgm ? '原始像素（电脑上的原图）' : '原始像素（向板上请求）';
    try {
      const img = await loadImg(`/api/scan/roi?name=${encodeURIComponent(scanView.name)}&x0=${r.x0}&y0=${r.y0}&w=${r.w}&h=${r.h}&step=${r.step}&kind=min`);
      if (key !== scanView.roiReq) return;
      const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
      const cx = c.getContext('2d', {willReadFrequently: true}); cx.drawImage(img, 0, 0);
      scanView.roi = img; scanView.roiPx = {r, data: cx.getImageData(0, 0, img.width, img.height).data};
      scanDraw();
    } catch (e) {
      scanView.roiReq = ''; scanView.roi = null; scanView.roiPx = null; scanDraw();
      $('scan-roi-label').textContent = scanView.info?.has_pgm ? '原图读取失败' : '原图不在电脑上，板上也取不到（板上已删掉 / 网口没配 / 结果接口没开）';
    }
  }, 60);
}

/* ---------- 绘制 ---------- */
function ovLayout(w, h) {   // 预览在画布里居中、等比、顶部对齐（玻璃前沿在上）；k：原图像素 → 画布像素
  const ov = scanView.ov; if (!ov) return null;
  const s = Math.min(w / ov.width, h / ov.height), dw = ov.width * s, dh = ov.height * s;
  return {s, ox: (w - dw) / 2, oy: 0, dw, dh, k: s / scanView.factor};
}
/* 原图局部 → 画布。不校正：等比放大。校正：横向 ×cosβ，纵向 ×(每行µm/每像素µm)，再按 sinβ 错切，屏幕上就是真实形状。
 * 框选时（step > 1）原图坐标先除以 step。 */
function roiMap(w, h, r) {
  const k = r.step || 1, rw = r.w / k, rh = r.h / k;
  const g = squareOn() ? scanGeom() : null;
  if (!g) {
    const s = Math.min(w / rw, h / rh);
    return {s: s / k, g: null, t: [s, 0, 0, s, 0, 0], fwd: (x, y) => [x / k * s, y / k * s], inv: (X, Y) => [X / s * k, Y / s * k]};
  }
  const W = rw * g.cos, H = rh * g.A + rw * Math.abs(g.sin), s = Math.min(w / W, h / H);
  const oy = g.sin < 0 ? -rw * g.sin * s : 0;
  const t = [s * g.cos, s * g.sin, 0, s * g.A, 0, oy];
  return {s: s / k, g, t, fwd: (x, y) => [t[0] * x / k, (t[1] * x + t[3] * y) / k + oy],
    inv: (X, Y) => { const x = X / t[0]; return [x * k, (Y - oy - t[1] * x) / t[3] * k]; }};
}
function scanDraw() {
  if (!$('scan-pane').classList.contains('active')) return;
  let fit = fitCanvas($('scan-ov'));
  if (fit && scanView.ov) {
    const {ctx, w, h} = fit, L = ovLayout(w, h);
    ctx.imageSmoothingEnabled = true; ctx.drawImage(scanView.ov, L.ox, L.oy, L.dw, L.dh);
    const pts = scanView.parts?.points;
    if (pts) {   // 板上颗粒：板内绿、靠边橙、板外灰
      const r = pts.length > 20000 ? 1 : 1.5;
      for (const [x, y, g] of pts) {
        if (g === 0 && !scanView.showOut) continue;
        ctx.fillStyle = GLASS_COLOR[g] || 'rgba(120,170,255,.9)'; ctx.fillRect(L.ox + x * L.k - r, L.oy + y * L.k - r, 2 * r, 2 * r);
      }
    }
    if (scanView.cands) {   // 电脑端候选画橙圈（太多时抽样画，最多约 4000 个）
      ctx.strokeStyle = 'rgba(255,176,32,.85)'; ctx.lineWidth = 1;
      const list = scanView.cands.candidates, step = Math.max(1, Math.floor(list.length / 4000));
      for (let i = 0; i < list.length; i += step) { const d = list[i]; ctx.beginPath(); ctx.arc(L.ox + d.cx * L.k, L.oy + d.cy * L.k, 3, 0, 7); ctx.stroke(); }
    }
    if (scanView.calib?.lattice) {   // 认出的点阵点画绿点
      ctx.fillStyle = 'rgba(60,200,110,.9)';
      for (const [x, y] of scanView.calib.lattice) ctx.fillRect(L.ox + x * L.k - 1, L.oy + y * L.k - 1, 2.5, 2.5);
    }
    const r = scanView.roiPx?.r, b = scanView.drag || scanView.box;
    if (b) { ctx.strokeStyle = '#ffb020'; ctx.lineWidth = 1.5; ctx.setLineDash([4, 3]); ctx.strokeRect(L.ox + b.x0 * L.k, L.oy + b.y0 * L.k, Math.max(3, (b.x1 - b.x0) * L.k), Math.max(3, (b.y1 - b.y0) * L.k)); ctx.setLineDash([]); }
    else if (r) { ctx.strokeStyle = '#4af'; ctx.lineWidth = 1.5; ctx.strokeRect(L.ox + r.x0 * L.k, L.oy + r.y0 * L.k, Math.max(3, r.w * L.k), Math.max(3, r.h * L.k)); }
  }
  fit = fitCanvas($('scan-roi'));
  if (fit && scanView.roi) {
    const {ctx, w, h} = fit, r = scanView.roiPx.r, M = roiMap(w, h, r);
    ctx.imageSmoothingEnabled = false;
    const dpr = window.devicePixelRatio || 1;   // fitCanvas 设的是 dpr 缩放，这里乘上去，restore 后回到 dpr
    ctx.save(); ctx.setTransform(...M.t.map(v => v * dpr)); ctx.drawImage(scanView.roi, 0, 0); ctx.restore();
    const box = (x0, y0, x1, y1) => {   // 原图坐标的框 → 画布上的四边形
      const q = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]].map(([x, y]) => M.fwd(x - r.x0, y - r.y0));
      ctx.beginPath(); q.forEach(([X, Y], i) => i ? ctx.lineTo(X, Y) : ctx.moveTo(X, Y)); ctx.closePath(); ctx.stroke();
    };
    const d = scanView.top[scanView.sel];
    if (d) { ctx.strokeStyle = '#ffb020'; ctx.lineWidth = 1.5; box(d.x0 - 1, d.y0 - 1, d.x1 + 1, d.y1 + 1); }
    const inView = c => c.x1 > r.x0 && c.x0 < r.x0 + r.w && c.y1 > r.y0 && c.y0 < r.y0 + r.h;
    if (r.step === 1) {
      ctx.lineWidth = 1;
      for (const c of scanView.top) if (inView(c)) { ctx.strokeStyle = c.glass === 'outside' ? 'rgba(150,156,166,.7)' : 'rgba(255,176,32,.6)'; box(c.x0, c.y0, c.x1, c.y1); }
      if (scanView.cands && scanView.cands.candidates.length < 200000) {
        ctx.strokeStyle = 'rgba(255,176,32,.6)';
        for (const c of scanView.cands.candidates) if (inView(c)) box(c.x0, c.y0, c.x1, c.y1);
      }
    }
    const s = M.s;
    $('scan-roi-pos').textContent = `x ${r.x0}–${r.x0 + r.w - 1} · y ${r.y0.toLocaleString()}–${(r.y0 + r.h - 1).toLocaleString()} · `
      + (r.step > 1 ? `框选区域，每 ${r.step}×${r.step} 取最暗 · ` : '')
      + (M.g ? `方像素 · ${(s / M.g.px).toFixed(2)} 屏幕像素/µm` : s >= 1 ? s.toFixed(1) + ' 屏幕像素/像素' : (1 / s).toFixed(1) + ' 像素/屏幕像素');
  }
}

/* ---------- 电脑端检测（论文对比用，只对电脑上的原图） ---------- */
function scanDetectShow() {
  const d = scanView.detect || {}, mine = d.name === scanView.name, running = d.status === 'running';
  $('scan-detect').disabled = !scanView.name || running || !scanView.info?.has_pgm;
  $('scan-detect-stop').hidden = !running;
  $('scan-detect-state').textContent = running ? `检测中 ${d.name}：${Math.round(100 * d.done_rows / d.height)} %，已找到 ${d.count} 个`
    : !mine ? (scanView.name && !scanView.info?.has_pgm ? '这片的原图不在电脑上（要先「整张传电脑」）。' : '')
    : d.status === 'done' ? `检测完成：${d.count} 个候选${d.truncated_blocks ? `，${d.truncated_blocks} 块被截断` : ''}。`
    : d.status === 'error' ? '检测失败：' + d.error : d.status === 'stopped' ? '检测已停止（没有保存结果）。' : '';
}
let detectTimer = 0;
async function scanDetectPoll() {
  clearTimeout(detectTimer);
  try {
    const r = await api('scans'); const prev = scanView.detect?.status; scanView.detect = r.detect || {};
    scanDetectShow();
    if (scanView.detect.status === 'running') detectTimer = setTimeout(scanDetectPoll, 700);
    else if (prev === 'running' && scanView.detect.name === scanView.name) { await scanLoadCands(); scanFillList(); scanCountsShow(latest.scan); scanDraw(); }
  } catch { detectTimer = setTimeout(scanDetectPoll, 2000); }
}

/* ---------- 标定板自动标定（后端 calib.py，只对电脑上的原图） ---------- */
async function scanLoadCalib() {
  scanView.calib = null;
  if (scanView.info?.has_pgm) {
    try { const r = await api('scan/calib?name=' + encodeURIComponent(scanView.name)); if (!r.none) scanView.calib = r; } catch { /* 没有结果 */ }
  }
  scanCalibShow();
}
const f3 = v => v == null ? '—' : Number(v).toFixed(3);
function scanCalibShow() {
  const j = scanView.calibJob || {}, running = ['running', 'fitting'].includes(j.status), mine = j.name === scanView.name;
  $('scan-calib').disabled = !scanView.name || running || !scanView.info?.has_pgm;
  $('scan-calib-stop').hidden = !running;
  $('scan-calib-state').textContent = running ? (j.status === 'fitting' ? `拟合点阵中（${j.dots} 个暗点）…` : `找点 ${j.name}：${j.height ? Math.round(100 * j.done_rows / j.height) : 0} %，${j.dots} 个暗点`)
    : !mine ? (scanView.name && !scanView.info?.has_pgm ? '原图在板上时用 设置 → 诊断 →「板上标定」（图源选整片扫描）。' : '')
    : j.status === 'error' ? '标定失败：' + j.error : j.status === 'stopped' ? '标定已停止。' : '';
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
    : '还没有设当前标定：长度换算用右上手填的传送速度，颗粒等效直径不显示。';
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
$('scan-storage').value = ['board', 'pc', 'sd'].includes(recall('sg-scan-storage2', 'board')) ? recall('sg-scan-storage2', 'board') : 'board';
$('scan-speed').value = recall('sg-scan-speed', '');
$('scan-storage').onchange = () => { store('sg-scan-storage2', $('scan-storage').value); scanUpdate(latest, uiReady()); };
$('scan-speed').onchange = () => { store('sg-scan-speed', $('scan-speed').value); scanUpdate(latest, uiReady()); if (scanView.name) scanOpen(scanView.name); };
$('scan-start').onclick = async () => {
  const sc = latest.scan || {}, opts = {seconds: Number($('scan-seconds').value), storage: $('scan-storage').value};
  if (sc.board_path) {
    const kept = sc.results_saved ? '它的检测结果、预览和小图已存电脑，会保留。' : sc.has_results === false ? '这片录的时候没检测，删了就没了。' : '它的检测结果还没取回电脑，删了就没了。';
    if (!(await ask('删掉板上上一片的原图？', `板上内存只放得下一片。开始新扫描会先删掉 ${sc.name} 的原图（${fmtMB(sc.bytes || 0)}）。\n${kept}`, '删掉并开始', true))) return;
    opts.replace = true;
  }
  act('scan', opts);
};
$('scan-stop').onclick = async () => {
  const s = latest, phase = s.scan?.phase;
  if (['sending', 'fetching'].includes(phase) && !(await ask('中断传输？', '板上原图会保留，之后可以再取。', '中断', true))) return;
  scanView.stopSent = phase + (s.job?.started || ''); scanUpdate(s, uiReady());
  post('interrupt');
};
$('scan-results').onclick = () => act('scan_results');
$('scan-refetch').onclick = async () => {
  const sc = latest.scan || {};
  if (await ask('整张原图传到电脑？', `${sc.name}：${fmtMB(sc.bytes || 0)}，千兆网约 ${Math.ceil((sc.bytes || 0) / 100e6)} 秒，百兆网约 ${Math.ceil((sc.bytes || 0) / 11e6 / 60)} 分钟。传完从板上删掉。`, '传到电脑')) act('scan_fetch');
};
$('scan-tosd').onclick = async () => { const sc = latest.scan || {}; if (await ask('整张原图存 SD 卡？', `${fmtMB(sc.bytes || 0)}，约 ${Math.ceil((sc.bytes || 0) / 19e6)} 秒，期间不要断电。写完从板上删掉。`, '存 SD 卡')) act('scan_sd'); };
$('scan-discard').onclick = async () => {
  const sc = latest.scan || {};
  if (await ask('删除板上这片扫描？', `板上内存里的 ${sc.name} 原图会被删除，不能恢复。` + (sc.results_saved ? '\n电脑上的检测结果、预览和小图保留。' : '\n检测结果还没取回电脑，也会一起删掉。'), '删除', true)) act('scan_discard');
};
$('scan-region-save').onclick = async () => {
  const b = scanView.box; if (!b) return;
  const w = b.x1 - b.x0, h = b.y1 - b.y0, mb = w * h / 1e6;
  if (await ask('框选区域存原图？', `x ${b.x0}–${b.x1 - 1}，y ${b.y0.toLocaleString()}–${(b.y1 - 1).toLocaleString()}：${w} × ${h.toLocaleString()}，约 ${mb.toFixed(1)} MB，原分辨率存到电脑扫描目录。`, '存到电脑'))
    act('scan_region', {x0: b.x0, y0: b.y0, w, h});
};
$('scan-reload').onclick = () => scanLoadList(undefined, true);
$('scan-list').onchange = () => { if ($('scan-list').value) scanOpen($('scan-list').value); };
$('scan-kind').querySelectorAll('button').forEach(b => b.onclick = async () => {
  scanView.kind = b.dataset.kind; $('scan-kind').querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
  if (!scanView.name) return;
  try { scanView.ov = await loadImg(`/api/scan/overview?name=${encodeURIComponent(scanView.name)}&kind=${scanView.kind}`); } catch { /* 留旧图 */ }
  scanDraw();
});
$('scan-cview').querySelectorAll('button').forEach(b => b.onclick = () => {
  scanView.cview = b.dataset.cview; $('scan-cview').querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b)); scanFillList();
});
$('scan-show-out').onchange = () => { scanView.showOut = $('scan-show-out').checked; scanDraw(); };
$('scan-zoom').onchange = () => { scanView.zoom = Number($('scan-zoom').value); scanView.box = null; scanRoiRefresh(); scanDraw(); };
/* 预览上：按下-松开不动 = 点选（看那一点的原分辨率局部）；拖动 = 框选（看整块，可以存原图） */
function ovPoint(e) {
  const r = $('scan-ov').getBoundingClientRect(), L = ovLayout(r.width, r.height); if (!L) return null;
  const x = Math.max(0, Math.min(scanView.W, (e.clientX - r.left - L.ox) / L.k)), y = Math.max(0, Math.min(scanView.H, (e.clientY - r.top - L.oy) / L.k));
  return {x, y, px: e.clientX, py: e.clientY};
}
$('scan-ov').onmousedown = e => { const p = ovPoint(e); if (p) scanView.drag = {start: p, x0: p.x, y0: p.y, x1: p.x, y1: p.y}; };
window.addEventListener('mousemove', e => {
  const d = scanView.drag; if (!d) return;
  const p = ovPoint(e); if (!p) return;
  Object.assign(d, {x0: Math.min(d.start.x, p.x), y0: Math.min(d.start.y, p.y), x1: Math.max(d.start.x, p.x), y1: Math.max(d.start.y, p.y)});
  scanDraw();
});
window.addEventListener('mouseup', e => {
  const d = scanView.drag; if (!d) return;
  scanView.drag = null;
  if (Math.abs(e.clientX - d.start.px) < 5 && Math.abs(e.clientY - d.start.py) < 5) {   // 点选
    scanView.box = null; scanView.cx = d.start.x; scanView.cy = d.start.y; scanView.sel = -1;
  } else {
    const b = {x0: Math.floor(d.x0), y0: Math.floor(d.y0), x1: Math.ceil(d.x1), y1: Math.ceil(d.y1)};
    scanView.box = b.x1 - b.x0 >= 16 && b.y1 - b.y0 >= 16 ? b : null; scanView.sel = -1;
  }
  scanUpdate(latest, uiReady()); scanDraw(); scanRoiRefresh();
});
$('scan-roi').onwheel = e => {
  if (!scanView.roiPx) return; e.preventDefault();
  if (scanView.box) { scanView.cx = (scanView.box.x0 + scanView.box.x1) / 2; scanView.cy = (scanView.box.y0 + scanView.box.y1) / 2; scanView.box = null; }
  const r = roiShape(), d = Math.sign(e.deltaY || e.deltaX);
  if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) scanView.cx = r.x0 + r.w / 2 + d * r.w / 4;
  else scanView.cy = r.y0 + r.h / 2 + d * r.h / 4;
  scanDraw(); scanRoiRefresh();
};
$('scan-roi').onmousemove = e => {
  const p = scanView.roiPx; if (!p) return;
  const b = e.currentTarget.getBoundingClientRect(), M = roiMap(b.width, b.height, p.r), k = p.r.step || 1;
  const [fx, fy] = M.inv(e.clientX - b.left, e.clientY - b.top), x = Math.floor(fx / k), y = Math.floor(fy / k);
  const g = scanGeom(), X = p.r.x0 + x * k, Y = p.r.y0 + y * k, iw = p.r.w / k, ih = p.r.h / k;
  const mm = g ? `  ≈ ${(X * g.px * g.cos / 1000).toFixed(3)} mm, ${((Y * g.dy + X * g.px * g.sin) / 1000).toFixed(3)} mm` : '';
  $('scan-readout').textContent = x >= 0 && y >= 0 && x < iw && y < ih ? `x ${X}  y ${Y.toLocaleString()}  灰度 ${p.data[(y * iw + x) * 4]}${k > 1 ? '（最暗）' : ''}${mm}` : '';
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
  try { await api('scan/calib_use', {name: scanView.name}); await scanCalibPoll(); toast('已设为当前标定。'); scanFillList(); scanRoiRefresh(); scanDraw(); } catch (e) { toast(e.message, true); }
};
$('scan-square').onchange = () => { scanView.roiReq = ''; scanRoiRefresh(); scanDraw(); };
document.querySelector('.mode[data-view="run"]').addEventListener('click', () => requestAnimationFrame(scanDraw));
if (window.ResizeObserver) new ResizeObserver(() => { scanDraw(); scanRoiRefresh(); }).observe($('scan-pane'));
document.addEventListener('workbench-ready', () => { scanLoadList(); scanDetectPoll(); scanCalibPoll(); });
