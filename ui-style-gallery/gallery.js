/* ============================================================
   Kairos Code · UI Style Atlas — gallery controller
   50 directions / CSS-variable driven / no build step
   ============================================================ */

const THEMES = [
  {id:'swiss',        n:'国际主义',        en:'Swiss International',  f:'极简', tone:'light', mods:['m-flat','m-ink'],                    sw:['#f2f1ec','#111214','#e2231a']},
  {id:'brutal',       n:'新粗野主义',      en:'Neo-Brutalism',        f:'极简', tone:'light', mods:['m-brutal'],                          sw:['#f4f1e8','#111111','#ff5c00']},
  {id:'bauhaus',      n:'包豪斯几何',      en:'Bauhaus Geometric',    f:'极简', tone:'light', mods:['m-flat','m-shape'],                  sw:['#f4f1e9','#1a1a1a','#e03a2f']},
  {id:'terminal',     n:'终端单色',        en:'Terminal Monochrome',  f:'极简', tone:'light', mods:['m-flat','m-ink','m-compact','m-mono'], sw:['#fbfbf9','#111111','#777777']},
  {id:'editorial',    n:'墨与纸',          en:'Ink & Paper Editorial',f:'极简', tone:'light', mods:['m-serif','m-paper'],                 sw:['#f6f3ea','#1c1a17','#a33224']},
  {id:'minimal',      n:'激进极简',        en:'Radical Minimal',      f:'极简', tone:'light', mods:['m-flat','m-ink','m-tall'],           sw:['#ffffff','#0a0a0a','#6a6a6a']},

  {id:'mocha',        n:'柔和暗紫',        en:'Catppuccin Mocha',     f:'深色', tone:'dark',  mods:[],                                    sw:['#1e1e2e','#cdd6f4','#cba6f7']},
  {id:'dracula',      n:'德古拉',          en:'Dracula',              f:'深色', tone:'dark',  mods:[],                                    sw:['#282a36','#f8f8f2','#bd93f9']},
  {id:'nord',         n:'北欧霜蓝',        en:'Nord Frost',           f:'深色', tone:'dark',  mods:['m-flat'],                            sw:['#2e3440','#eceff4','#88c0d0']},
  {id:'tokyo',        n:'东京夜',          en:'Tokyo Night',          f:'深色', tone:'dark',  mods:['m-glow'],                            sw:['#1a1b26','#c0caf5','#7aa2f7']},
  {id:'onedark',      n:'原子暗色',        en:'One Dark Pro',         f:'深色', tone:'dark',  mods:[],                                    sw:['#282c34','#abb2bf','#61afef']},
  {id:'oled',         n:'纯黑单绿',        en:'Vantablack OLED',      f:'深色', tone:'dark',  mods:['m-glow','m-ink'],                    sw:['#000000','#f2f2f2','#00e08a']},
  {id:'carbon',       n:'碳纤维琥珀',      en:'Carbon Fiber',         f:'深色', tone:'dark',  mods:['m-texture'],                         sw:['#17191c','#e6e8ea','#f0a500']},
  {id:'gruvbox',      n:'暖棕复古',        en:'Gruvbox Warm',         f:'深色', tone:'dark',  mods:[],                                    sw:['#282828','#ebdbb2','#fe8019']},

  {id:'luxury',       n:'编辑式奢华',      en:'Editorial Luxury',     f:'精致', tone:'light', mods:['m-serif','m-paper','m-noise'],       sw:['#faf7f0','#24201a','#8a6a3c']},
  {id:'deco',         n:'装饰艺术黑金',    en:'Art Deco Noir',        f:'精致', tone:'dark',  mods:['m-deco','m-serif'],                  sw:['#0e1512','#f2e6c8','#d4af37']},
  {id:'wabi',         n:'侘寂',            en:'Wabi-sabi',            f:'精致', tone:'light', mods:['m-serif','m-paper','m-ink','m-tall'],sw:['#eae5da','#33302a','#9c4a37']},
  {id:'finance',      n:'瑞士金融',        en:'Swiss Financial',      f:'精致', tone:'light', mods:['m-serif','m-ink','m-flat'],          sw:['#f7f8f7','#10233a','#b08d3f']},
  {id:'espresso',     n:'暖浓缩',          en:'Warm Espresso',        f:'精致', tone:'light', mods:['m-serif','m-paper'],                 sw:['#f3ece3','#3b2b22','#8b4a2f']},
  {id:'structural',   n:'软结构主义',      en:'Soft Structuralism',   f:'精致', tone:'light', mods:[],                                    sw:['#f0f1f2','#16181b','#3a5bd9']},

  {id:'crt',          n:'琥珀显像管',      en:'Retro CRT Amber',      f:'复古', tone:'dark',  mods:['m-scan','m-glow','m-mono'],          sw:['#100c05','#ffb642','#ffc257']},
  {id:'pixel',        n:'像素游戏',        en:'8-bit Pixel',          f:'复古', tone:'light', mods:['m-pixel'],                           sw:['#dcd6c0','#1a1a2e','#d8315b']},
  {id:'seventies',    n:'七十年代丰收',    en:'70s Harvest',          f:'复古', tone:'light', mods:[],                                    sw:['#f4e9cf','#3d3218','#c85a1f']},
  {id:'y2k',          n:'千禧铬金属',      en:'Y2K Chrome',           f:'复古', tone:'light', mods:['m-glow'],                            sw:['#e8ecf7','#1b2350','#3b5bff']},
  {id:'vapor',        n:'蒸汽波',          en:'Vaporwave',            f:'复古', tone:'dark',  mods:['m-grid','m-glow'],                   sw:['#1b1033','#f5e9ff','#ff71ce']},
  {id:'memphis',      n:'孟菲斯',          en:'Memphis Pop',          f:'复古', tone:'light', mods:['m-shape','m-flat'],                  sw:['#fdf6e3','#1b1b2e','#ff3d7f']},
  {id:'blueprint',    n:'复古蓝图',        en:'Vintage Blueprint',    f:'复古', tone:'dark',  mods:['m-grid','m-mono'],                   sw:['#0d3b66','#eaf2fb','#f4d35e']},
  {id:'letterpress',  n:'凸版套印',        en:'Letterpress',          f:'复古', tone:'light', mods:['m-paper','m-serif'],                 sw:['#f0e8d8','#25364a','#b3402f']},

  {id:'pastel',       n:'马卡龙',          en:'Soft Pastel',          f:'柔和', tone:'light', mods:[],                                    sw:['#f7f3fb','#3a3350','#9b7bd4']},
  {id:'scandinavian', n:'北欧空气感',      en:'Scandinavian Airy',    f:'柔和', tone:'light', mods:['m-flat','m-ink','m-tall'],           sw:['#fafaf8','#2b302e','#7a9e8e']},
  {id:'neu',          n:'新拟态',          en:'Neumorphism',          f:'柔和', tone:'light', mods:['m-neu'],                             sw:['#e8ecf1','#3d4757','#5b7cfa']},
  {id:'clay',         n:'黏土拟态',        en:'Claymorphism',         f:'柔和', tone:'light', mods:['m-clay'],                            sw:['#f0e9e4','#4a3b36','#e08a6a']},
  {id:'frosted',      n:'克制毛玻璃',      en:'Frosted Glass',        f:'柔和', tone:'light', mods:['m-glass'],                           sw:['#eaf0f7','#233349','#3f7fd8']},
  {id:'lavender',     n:'薰衣草薄雾',      en:'Lavender Mist',        f:'柔和', tone:'light', mods:[],                                    sw:['#f3f0fa','#332b4d','#8a76d4']},

  {id:'tufte',        n:'极致数据墨水',    en:'Data-Ink Tufte',       f:'数据', tone:'light', mods:['m-ink','m-serif','m-flat'],          sw:['#fdfcf9','#1a1a1a','#b23a2e']},
  {id:'hud',          n:'军用抬头显示',    en:'HUD Military',         f:'数据', tone:'dark',  mods:['m-hud','m-compact'],                 sw:['#0a1008','#b8e88f','#d8f25a']},
  {id:'cyber',        n:'赛博细网格',      en:'Cyber Grid',           f:'数据', tone:'dark',  mods:['m-grid','m-mono'],                   sw:['#070d12','#cfe9f2','#22d3a6']},
  {id:'techdraw',     n:'工程制图',        en:'Blueprint Technical',  f:'数据', tone:'light', mods:['m-grid','m-outline','m-mono'],       sw:['#f4f7f9','#16384f','#0f6fa8']},
  {id:'lab',          n:'仪器面板',        en:'Lab Instrument',       f:'数据', tone:'dark',  mods:['m-hud','m-outline','m-compact'],     sw:['#121417','#e0e4e6','#f2a03d']},
  {id:'circuit',      n:'电路板',          en:'Circuit Board',        f:'数据', tone:'dark',  mods:['m-grid','m-texture'],                sw:['#08281c','#d5f0dc','#f0c04a']},
  {id:'quant',        n:'量化终端',        en:'Quant Terminal',       f:'数据', tone:'dark',  mods:['m-flat','m-ink','m-compact','m-mono'],sw:['#0a0a0a','#ffb000','#ff7300']},

  {id:'magazine',     n:'杂志大衬线',      en:'Magazine Serif',       f:'编辑', tone:'light', mods:['m-serif','m-paper'],                 sw:['#fbf7f0','#1c1a18','#c2452d']},
  {id:'newspaper',    n:'报纸密排',        en:'Newspaper Grid',       f:'编辑', tone:'light', mods:['m-serif','m-ink','m-flat','m-compact'],sw:['#f4f1e8','#1a1a18','#8b2b20']},
  {id:'zine',         n:'手工复印志',      en:'Zine Punk',            f:'编辑', tone:'light', mods:['m-brutal','m-noise'],               sw:['#efece2','#111111','#e8112d']},
  {id:'swissposter',  n:'瑞士海报',        en:'Swiss Poster',         f:'编辑', tone:'light', mods:['m-flat','m-ink'],                    sw:['#e8e6df','#111111','#e2231a']},

  {id:'terracotta',   n:'陶土大地',        en:'Terracotta Earth',     f:'自然', tone:'light', mods:['m-paper','m-serif'],                 sw:['#f2e6d9','#4a3327','#b9613c']},
  {id:'botanical',    n:'植物鼠尾草',      en:'Botanical Sage',       f:'自然', tone:'light', mods:['m-serif'],                           sw:['#f1f4ec','#2c3a2c','#5b7a52']},
  {id:'ocean',        n:'深海',            en:'Ocean Deep',           f:'自然', tone:'dark',  mods:['m-glass','m-glow'],                  sw:['#062433','#e4f4f7','#3fd0c9']},

  {id:'inkcn',        n:'中式水墨',        en:'Chinese Ink Wash',     f:'地域', tone:'light', mods:['m-paper','m-serif','m-stamp'],       sw:['#f2ede2','#23211d','#a8322a']},
  {id:'japan',        n:'极简和风',        en:'Japanese Minimal',     f:'地域', tone:'light', mods:['m-serif','m-ink','m-paper'],         sw:['#f7f5f0','#1f2220','#b4462f']}
];

const FAMILIES = ['极简','深色','精致','复古','柔和','数据','编辑','自然','地域'];

/* ---------------- state ---------------- */
const state = {
  index: 0,
  tone: 'all',
  family: 'all',
  query: '',
  onlyFav: false,
  favs: loadFavs()
};

const $ = (s) => document.querySelector(s);
const stage       = $('#stage');
const themeList   = $('#themeList');
const searchInput = $('#search');
const listCount   = $('#listCount');
const familyChips = $('#familyChips');
let toastTimer = null;
let suppressHash = false;

function loadFavs(){
  try { return new Set(JSON.parse(localStorage.getItem('kairos-atlas-favs') || '[]')); }
  catch { return new Set(); }
}
function saveFavs(){
  try { localStorage.setItem('kairos-atlas-favs', JSON.stringify([...state.favs])); } catch {}
}

function matches(t){
  if (state.tone !== 'all' && t.tone !== state.tone) return false;
  if (state.family !== 'all' && state.family !== '__fav' && t.f !== state.family) return false;
  if (state.family === '__fav' && !state.favs.has(t.id)) return false;
  if (state.onlyFav && !state.favs.has(t.id)) return false;
  if (state.query){
    const q = state.query.toLowerCase();
    const hay = (t.id + ' ' + t.n + ' ' + t.en + ' ' + t.f).toLowerCase();
    if (!hay.includes(q)) return false;
  }
  return true;
}
function visible(){ return THEMES.filter(matches); }

/* ---------------- render ---------------- */
function renderChips(){
  const chips = [
    `<button class="fchip${state.family==='all'?' on':''}" data-family="all">全部</button>`,
    `<button class="fchip${state.family==='__fav'?' on':''}" data-family="__fav">★ 收藏</button>`,
    ...FAMILIES.map(f => `<button class="fchip${state.family===f?' on':''}" data-family="${f}">${f}</button>`)
  ];
  familyChips.innerHTML = chips.join('');
}

function renderList(){
  const vis = visible();
  listCount.textContent = `${vis.length} / ${THEMES.length}`;
  const visIds = new Set(vis.map(t => t.id));

  themeList.innerHTML = THEMES.map((t, i) => {
    const hidden = !visIds.has(t.id);
    const on = i === state.index;
    const fav = state.favs.has(t.id);
    return `<div class="theme-item${hidden?' hidden':''}${on?' on':''}${fav?' fav':''}" data-id="${t.id}" data-index="${i}" title="${t.en} · ${t.f} · ${t.tone}">
      <span class="ti-num">${String(i+1).padStart(2,'0')}</span>
      <span class="ti-sw">${t.sw.map(c=>`<i style="background:${c}"></i>`).join('')}</span>
      <span class="ti-txt"><b>${t.n}</b><span>${t.f} · ${t.en}</span></span>
      <span class="ti-fav">★</span>
    </div>`;
  }).join('');

  if (vis.length === 0){
    themeList.insertAdjacentHTML('beforeend',
      `<div class="sb-empty">没有匹配的方向。<br>换个关键词或清除筛选试试。</div>`);
  }
}

function applyTheme(index, opts = {}){
  state.index = index;
  const t = THEMES[index];

  stage.setAttribute('data-theme', t.id);
  stage.className = t.mods.join(' ');

  $('#nowIndex').textContent = String(index + 1).padStart(2, '0');
  $('#nowName').textContent  = t.en;
  $('#nowEn').textContent    = `${t.n} · ${t.f} · ${t.tone === 'dark' ? '深色' : '浅色'}`;
  $('#stId').textContent     = t.id;
  $('#stFamily').textContent = t.f;
  $('#stTone').textContent   = t.tone.toUpperCase();
  $('#btnFav').textContent   = state.favs.has(t.id) ? '★' : '☆';
  $('#btnFav').classList.toggle('on', state.favs.has(t.id));

  themeList.querySelectorAll('.theme-item').forEach(el => {
    el.classList.toggle('on', +el.dataset.index === index);
  });
  const active = themeList.querySelector('.theme-item.on');
  if (active && !opts.noScroll) active.scrollIntoView({block:'nearest'});

  if (!opts.noHash && !suppressHash){
    history.replaceState(null, '', '#' + t.id);
  }
}

function toast(msg){
  const el = $('#toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 1500);
}

function navigate(step){
  const vis = visible();
  if (!vis.length) return;
  const pos = vis.findIndex(t => t.id === THEMES[state.index].id);
  const nextPos = pos === -1 ? 0 : (pos + step + vis.length) % vis.length;
  applyTheme(THEMES.indexOf(vis[nextPos]));
}

function refresh(){
  renderList();
  const vis = visible();
  if (vis.length && !vis.some(t => t.id === THEMES[state.index].id)){
    applyTheme(THEMES.indexOf(vis[0]));
  }
}

/* ---------------- events ---------------- */
themeList.addEventListener('click', (e) => {
  const item = e.target.closest('.theme-item');
  if (item) applyTheme(+item.dataset.index);
});

$('#toneChips').addEventListener('click', (e) => {
  const b = e.target.closest('.chip');
  if (!b) return;
  state.tone = b.dataset.tone;
  $('#toneChips').querySelectorAll('.chip').forEach(c => c.classList.toggle('on', c === b));
  refresh();
});

familyChips.addEventListener('click', (e) => {
  const b = e.target.closest('.fchip');
  if (!b) return;
  const f = b.dataset.family;
  state.family = (state.family === f && f !== 'all') ? 'all' : f;
  renderChips();
  refresh();
});

searchInput.addEventListener('input', () => {
  state.query = searchInput.value.trim();
  refresh();
});

$('#btnPrev').addEventListener('click', () => navigate(-1));
$('#btnNext').addEventListener('click', () => navigate(1));
$('#btnShuffle').addEventListener('click', () => {
  const vis = visible();
  if (!vis.length) return;
  let pick;
  do { pick = vis[Math.floor(Math.random() * vis.length)]; }
  while (vis.length > 1 && pick.id === THEMES[state.index].id);
  applyTheme(THEMES.indexOf(pick));
  toast('随机：' + pick.en);
});
$('#btnFav').addEventListener('click', () => {
  const id = THEMES[state.index].id;
  if (state.favs.has(id)) { state.favs.delete(id); toast('已取消收藏'); }
  else { state.favs.add(id); toast('已收藏 ' + id); }
  saveFavs(); renderList();
  $('#btnFav').textContent = state.favs.has(id) ? '★' : '☆';
  $('#btnFav').classList.toggle('on', state.favs.has(id));
});
$('#btnCopy').addEventListener('click', async () => {
  const id = THEMES[state.index].id;
  try { await navigator.clipboard.writeText(id); }
  catch {
    const ta = document.createElement('textarea');
    ta.value = id; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); } catch {}
    ta.remove();
  }
  toast('已复制：' + id);
});

document.addEventListener('keydown', (e) => {
  const typing = document.activeElement === searchInput;
  if (e.key === 'Escape') {
    if (typing) { searchInput.value = ''; state.query = ''; refresh(); searchInput.blur(); }
    return;
  }
  if (typing) return;
  if (e.key === '/') { e.preventDefault(); searchInput.focus(); return; }
  if (e.key === 'ArrowLeft')  { e.preventDefault(); navigate(-1); }
  if (e.key === 'ArrowRight') { e.preventDefault(); navigate(1); }
  if (e.key === 'r' || e.key === 'R') $('#btnShuffle').click();
  if (e.key === 'f' || e.key === 'F') $('#btnFav').click();
});

window.addEventListener('hashchange', () => {
  if (suppressHash) return;
  const id = location.hash.slice(1);
  const i = THEMES.findIndex(t => t.id === id);
  if (i >= 0) applyTheme(i, {noHash:true});
});

/* ---------------- boot ---------------- */
renderChips();
renderList();
const fromHash = location.hash.slice(1);
const bootIndex = Math.max(0, THEMES.findIndex(t => t.id === fromHash));
suppressHash = true;
applyTheme(bootIndex, {noHash:true});
suppressHash = false;
