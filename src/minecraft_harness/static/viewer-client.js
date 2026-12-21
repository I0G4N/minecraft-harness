(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const pathParts = window.location.pathname.split('/').filter(Boolean);
  const agentId = pathParts[0] === 'viewer-proxy' && pathParts[1] ? decodeURIComponent(pathParts[1]) : 'player1';
  const params = new URLSearchParams(window.location.search);
  const runId = params.get('run') || '';

  const QUALITY_PROFILES = {
    fast: { label: '画质: 流畅', ratio: 0.65, fps: 24, far: 52 },
    balanced: { label: '画质: 均衡', ratio: 1.0, fps: 30, far: 72 },
    native: { label: '画质: 原画', ratio: Math.min(2, window.devicePixelRatio || 1), fps: 60, far: 112 },
  };
  const QUALITY_ORDER = ['fast', 'balanced', 'native'];

  const ITEM_ZH = {
    dirt: '泥土', cobblestone: '圆石', oak_planks: '橡木板', birch_planks: '白桦木板', spruce_planks: '云杉木板',
    oak_log: '橡木原木', birch_log: '白桦原木', stick: '木棍', crafting_table: '工作台', furnace: '熔炉',
    chest: '箱子', torch: '火把', coal: '煤炭', charcoal: '木炭', iron_ingot: '铁锭', raw_iron: '粗铁',
    gold_ingot: '金锭', diamond: '钻石', obsidian: '黑曜石', flint: '燧石', flint_and_steel: '打火石',
    bucket: '铁桶', water_bucket: '水桶', lava_bucket: '岩浆桶', shield: '盾牌', bow: '弓', arrow: '箭',
    wooden_pickaxe: '木镐', wooden_sword: '木剑', wooden_axe: '木斧', wooden_shovel: '木锹',
    stone_pickaxe: '石镐', stone_sword: '石剑', stone_axe: '石斧', stone_shovel: '石锹',
    iron_pickaxe: '铁镐', iron_sword: '铁剑', iron_axe: '铁斧', iron_shovel: '铁锹',
    diamond_pickaxe: '钻石镐', diamond_sword: '钻石剑', diamond_axe: '钻石斧',
    iron_helmet: '铁头盔', iron_chestplate: '铁胸甲', iron_leggings: '铁护腿', iron_boots: '铁靴子',
    diamond_helmet: '钻石头盔', diamond_chestplate: '钻石胸甲', diamond_leggings: '钻石护腿', diamond_boots: '钻石靴子',
    ender_pearl: '末影珍珠', blaze_rod: '烈焰棒', blaze_powder: '烈焰粉', ender_eye: '末影之眼',
    apple: '苹果', bread: '面包', wheat: '小麦', beef: '生牛肉', cooked_beef: '牛排', porkchop: '生猪排',
    cooked_porkchop: '熟猪排', mutton: '生羊肉', cooked_mutton: '熟羊肉', chicken: '生鸡肉', cooked_chicken: '熟鸡肉',
    granite: '花岗岩', diorite: '闪长岩', andesite: '安山岩', gravel: '沙砾', sand: '沙子', netherrack: '下界岩',
  };

  const ARMOR_POINTS = {
    leather_helmet: 1, leather_chestplate: 3, leather_leggings: 2, leather_boots: 1,
    golden_helmet: 2, golden_chestplate: 5, golden_leggings: 3, golden_boots: 1,
    chainmail_helmet: 2, chainmail_chestplate: 5, chainmail_leggings: 4, chainmail_boots: 1,
    iron_helmet: 2, iron_chestplate: 6, iron_leggings: 5, iron_boots: 2,
    diamond_helmet: 3, diamond_chestplate: 8, diamond_leggings: 6, diamond_boots: 3,
    netherite_helmet: 3, netherite_chestplate: 8, netherite_leggings: 6, netherite_boots: 3,
  };

  const PLAYER_PROFILES = [
    { avatar: '/figure-assets/avatar_0.png', skin: '/viewer-assets/textures/1.20.1/entity/player/wide/steve.png', skinName: 'Steve', color: '#4d8ce8' },
    { avatar: '/figure-assets/avatar_1.png', skin: '/viewer-assets/textures/1.20.1/entity/player/wide/alex.png', skinName: 'Alex', color: '#e08238' },
    { avatar: '/figure-assets/avatar_2.png', skin: '/viewer-assets/textures/1.20.1/entity/player/wide/ari.png', skinName: 'Ari', color: '#53b848' },
    { avatar: '/figure-assets/avatar_3.png', skin: '/viewer-assets/textures/1.20.1/entity/player/wide/kai.png', skinName: 'Kai', color: '#ba55d3' },
  ];
  const EXTRA_SKINS = ['efe', 'makena', 'noor', 'sunny', 'zuri'];
  const EXTRA_COLORS = ['#4db6ac', '#f06292', '#ffd54f', '#90a4ae', '#a1887f'];
  function playerProfile(name) {
    const s = String(name || '');
    const m = s.match(/^player(\d+)$/i);
    const idx = m ? Math.max(0, Number(m[1]) - 1) : ([...s].reduce((acc, ch) => acc + ch.charCodeAt(0), 0) % 4);
    if (idx < PLAYER_PROFILES.length) return PLAYER_PROFILES[idx];
    const ex = (idx - PLAYER_PROFILES.length) % EXTRA_SKINS.length;
    const skinId = EXTRA_SKINS[ex];
    return {
      avatar: `/figure-assets/avatar_${idx % 4}.png`,
      skin: `/viewer-assets/textures/1.20.1/entity/player/wide/${skinId}.png`,
      skinName: skinId.charAt(0).toUpperCase() + skinId.slice(1),
      color: EXTRA_COLORS[ex],
    };
  }
  const myProfile = playerProfile(agentId);
  const vAvatarEl = $('v-avatar');
  if (vAvatarEl) {
    vAvatarEl.src = myProfile.avatar;
    vAvatarEl.title = `${agentId} · ${myProfile.skinName}`;
    vAvatarEl.style.borderColor = myProfile.color;
  }

  const state = {
    cameraMode: params.get('mode') === 'third' ? 'third' : 'first',
    quality: QUALITY_PROFILES[params.get('quality')] ? params.get('quality') : 'fast',
    isThumb: params.get('thumb') === '1',
    paused: false,
    showHud: params.get('hud') !== '0',
    invOpen: false,
    tier2Active: false,
    hud: null,
    lastSwingCount: 0,
    swingAnim: 0,
    fpsCount: 0,
    fpsLastAt: performance.now(),
    fpsDisplay: 0,
  };

  if (state.isThumb) document.body.classList.add('is-thumb');
  if (!state.showHud) document.body.classList.add('hide-hud');

  // Item texture fallback helper (auto-cascades items -> blocks -> _front -> _top)
  const BLOCK_FIRST = new Set([
    'dirt', 'cobblestone', 'stone', 'oak_planks', 'birch_planks', 'spruce_planks', 'jungle_planks', 'acacia_planks',
    'oak_log', 'birch_log', 'spruce_log', 'crafting_table', 'furnace', 'obsidian', 'granite', 'diorite', 'andesite',
    'gravel', 'sand', 'netherrack', 'nether_bricks', 'stone_bricks', 'end_stone', 'torch', 'oak_sapling', 'hay_block',
    'bookshelf', 'cobbled_deepslate', 'deepslate', 'iron_ore', 'coal_ore', 'diamond_ore', 'copper_ore', 'gold_ore',
  ]);
  function itemCandidates(name) {
    if (!name) return [];
    if (name === 'shield') return ['/mc-textures/items/empty_armor_slot_shield.png'];
    if (name === 'furnace') return ['/mc-textures/blocks/furnace_front.png'];
    if (name === 'crafting_table') return ['/mc-textures/blocks/crafting_table_front.png'];
    if (name === 'chest') return ['/ui-assets/oak_planks.png'];
    if (name.endsWith('_bed')) return ['/mc-textures/items/red_bed.png', '/mc-textures/blocks/oak_planks.png'];
    if (BLOCK_FIRST.has(name)) {
      return [
        `/mc-textures/blocks/${name}.png`,
        `/mc-textures/blocks/${name}_front.png`,
        `/mc-textures/blocks/${name}_top.png`,
        `/mc-textures/items/${name}.png`,
      ];
    }
    return [
      `/mc-textures/items/${name}.png`,
      `/mc-textures/blocks/${name}.png`,
      `/mc-textures/blocks/${name}_front.png`,
      `/mc-textures/blocks/${name}_top.png`,
    ];
  }

  function createItemImg(name) {
    const cands = itemCandidates(name);
    if (!cands.length) return null;
    const img = document.createElement('img');
    img.className = 'item-img';
    img.alt = name;
    let idx = 0;
    img.src = cands[0];
    img.addEventListener('error', () => {
      idx += 1;
      if (idx < cands.length) {
        img.src = cands[idx];
      } else {
        const span = document.createElement('span');
        span.className = 'abbr';
        span.textContent = name.replace(/_/g, ' ').slice(0, 6);
        img.replaceWith(span);
      }
    });
    return img;
  }

  // Tooltip tracking
  const tooltipEl = $('mc-tooltip');
  function showTip(item, slotNum, ev) {
    if (!item) { tooltipEl.hidden = true; return; }
    const zh = ITEM_ZH[item.name] || item.name;
    tooltipEl.textContent = '';
    const title = document.createElement('div');
    title.textContent = `${zh} ×${item.count || 1}`;
    const sub = document.createElement('small');
    sub.textContent = `${item.name} · slot #${slotNum}`;
    tooltipEl.append(title, sub);
    tooltipEl.hidden = false;
    moveTip(ev);
  }
  function moveTip(ev) {
    if (tooltipEl.hidden) return;
    const x = Math.min(window.innerWidth - tooltipEl.offsetWidth - 10, ev.clientX + 12);
    const y = Math.max(8, ev.clientY - tooltipEl.offsetHeight - 10);
    tooltipEl.style.left = Math.max(6, x) + 'px';
    tooltipEl.style.top = y + 'px';
  }
  function hideTip() { tooltipEl.hidden = true; }

  function renderStatIcons(container, value, maxVal, emptyUrl, fullUrl, halfUrl, reverse = false) {
    container.textContent = '';
    const v = typeof value === 'number' ? value : 0;
    for (let i = 0; i < 10; i++) {
      const idx = reverse ? (9 - i) : i;
      const rem = v - idx * 2;
      const cell = document.createElement('span');
      cell.className = 'mc-stat-cell';
      const bg = document.createElement('img');
      bg.src = emptyUrl;
      cell.append(bg);
      if (rem >= 2) {
        const fg = document.createElement('img');
        fg.src = fullUrl;
        cell.append(fg);
      } else if (rem >= 1) {
        const fg = document.createElement('img');
        fg.src = halfUrl;
        cell.append(fg);
      }
      container.append(cell);
    }
  }

  function makeSlotNode(item, slotNum, { cls = 'mc-slot', selected = false, changed = false, emptyHint = null, onClick = null } = {}) {
    const el = document.createElement('div');
    el.className = cls + (selected ? ' selected' : '') + (changed ? ' changed' : '');
    if (item && item.name) {
      const img = createItemImg(item.name);
      if (img) el.append(img);
      if (item.count > 1) {
        const cnt = document.createElement('span');
        cnt.className = 'cnt';
        cnt.textContent = String(item.count);
        el.append(cnt);
      }
    } else if (emptyHint) {
      const h = document.createElement('img');
      h.className = 'hint-img';
      h.src = emptyHint;
      el.append(h);
    }
    el.addEventListener('mouseenter', (ev) => showTip(item, slotNum, ev));
    el.addEventListener('mousemove', moveTip);
    el.addEventListener('mouseleave', hideTip);
    if (onClick) el.addEventListener('click', onClick);
    return el;
  }

  let heldItemUpdater = null;
  let skyUpdater = null;
  let lastHudSig = '';

  function renderHud() {
    const hud = state.hud;
    if (!hud) return;
    if (skyUpdater && hud.dimension) skyUpdater(hud.dimension);
    const inv = Array.isArray(hud.inventory) ? hud.inventory : [];
    const bySlot = Object.create(null);
    for (const it of inv) {
      if (it && typeof it.slot === 'number') bySlot[it.slot] = it;
    }
    const heldSlot = typeof hud.quickBarSlot === 'number'
      ? (36 + Math.max(0, Math.min(8, hud.quickBarSlot)))
      : (typeof hud.held_slot === 'number' ? hud.held_slot : 36);
    const heldItem = hud.heldItem || bySlot[heldSlot] || null;
    const offhand = bySlot[45] || inv.find((it) => it && it.name === 'shield') || null;
    const chSet = new Set(Array.isArray(hud.changed_slots) ? hud.changed_slots : []);

    // Update 3D right-hand held item in first-person camera
    if (heldItemUpdater) heldItemUpdater(heldItem ? heldItem.name : null);
    if (typeof hud.swingCount === 'number' && hud.swingCount !== state.lastSwingCount) {
      state.lastSwingCount = hud.swingCount;
      state.swingAnim = 1.0;
    }

    const sig = JSON.stringify([hud.health, hud.food, heldSlot, hud.xpLevel, hud.xpProgress, inv, hud.deltas, hud.openWindow, state.invOpen]);
    if (sig === lastHudSig) return;
    lastHudSig = sig;

    // Armor score from slots 5..8
    let armorScore = 0;
    for (const s of [5, 6, 7, 8]) {
      if (bySlot[s] && ARMOR_POINTS[bySlot[s].name]) armorScore += ARMOR_POINTS[bySlot[s].name];
    }
    const armorBar = $('mc-armor-bar');
    if (armorScore > 0) {
      armorBar.hidden = false;
      renderStatIcons(armorBar, armorScore, 20,
        '/mc-textures/gui/sprites/hud/armor_empty.png',
        '/mc-textures/gui/sprites/hud/armor_full.png',
        '/mc-textures/gui/sprites/hud/armor_half.png');
    } else {
      armorBar.hidden = true;
    }

    renderStatIcons($('mc-heart-bar'), hud.health ?? 20, 20,
      '/mc-textures/gui/sprites/hud/heart/container.png',
      '/mc-textures/gui/sprites/hud/heart/full.png',
      '/mc-textures/gui/sprites/hud/heart/half.png');

    renderStatIcons($('mc-food-bar'), hud.food ?? 20, 20,
      '/mc-textures/gui/sprites/hud/food_empty.png',
      '/mc-textures/gui/sprites/hud/food_full.png',
      '/mc-textures/gui/sprites/hud/food_half.png', true);

    const xpPct = typeof hud.xpProgress === 'number'
      ? Math.round(Math.max(0, Math.min(1, hud.xpProgress)) * 100)
      : (typeof hud.ctx_tokens === 'number' ? Math.min(100, Math.round((hud.ctx_tokens / 112000) * 100)) : 0);
    $('mc-xp-fill').style.width = xpPct + '%';
    $('mc-xp-lvl').textContent = typeof hud.xpLevel === 'number' && hud.xpLevel > 0 ? String(hud.xpLevel) : '';

    // Deltas
    const deltaEl = $('mc-hud-delta');
    deltaEl.textContent = '';
    for (const d of (hud.deltas || []).slice(0, 4)) {
      const chip = document.createElement('span');
      chip.className = 'mc-delta-chip' + (d.delta < 0 ? ' neg' : '');
      chip.textContent = `${d.delta > 0 ? '+' : ''}${d.delta} ${ITEM_ZH[d.name] || d.name}`;
      deltaEl.append(chip);
    }

    // Offhand + 9-slot Mojang Hotbar
    const offBox = $('mc-offhand');
    offBox.textContent = '';
    offBox.append(makeSlotNode(offhand, 45, {
      emptyHint: '/mc-textures/items/empty_armor_slot_shield.png',
      onClick: () => toggleInv(true),
    }));

    const hb = $('mc-hotbar');
    hb.textContent = '';
    for (let i = 0; i < 9; i++) {
      const s = 36 + i;
      hb.append(makeSlotNode(bySlot[s], s, {
        selected: s === heldSlot,
        changed: chSet.has(s),
        onClick: () => toggleInv(true),
      }));
    }

    $('mc-held-name').textContent = heldItem
      ? `${ITEM_ZH[heldItem.name] || heldItem.name} (${heldItem.name})`
      : '';

    // Render 1:1 Mojang Inventory / Open Container if open (or auto-show openWindow in Tier 2)
    if (state.invOpen) {
      renderInventoryModal(bySlot, chSet, heldSlot, offhand, hud);
    }
  }

  function renderInventoryModal(bySlot, chSet, heldSlot, offhand, hud) {
    const panel = $('mc-inv-panel');
    panel.textContent = '';

    const hdr = document.createElement('div');
    hdr.className = 'mc-inv-header-bar';
    const title = document.createElement('span');
    title.textContent = `${agentId} · ${state.tier2Active ? '实时 4Hz 容器/背包流' : 's8 实测槽位快照 #' + (hud.event_seq || '')}`;
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'v-btn';
    closeBtn.textContent = '关闭 [E]';
    closeBtn.addEventListener('click', () => toggleInv(false));
    hdr.append(title, closeBtn);
    panel.append(hdr);

    // Tier 2 live openWindow (chest / furnace / crafting table) above inventory
    if (hud.openWindow && Array.isArray(hud.openWindow.slots) && hud.openWindow.slots.length) {
      const ow = document.createElement('div');
      ow.className = 'mc-open-win';
      const oTitle = document.createElement('strong');
      oTitle.textContent = `当前打开容器：${hud.openWindow.title || hud.openWindow.type || 'Container'}`;
      ow.append(oTitle);
      const grid = document.createElement('div');
      grid.className = 'mc-open-win-grid';
      for (const sItem of hud.openWindow.slots.slice(0, 54)) {
        grid.append(makeSlotNode(sItem.item, sItem.slot, { cls: 'mc-open-win-slot' }));
      }
      ow.append(grid);
      panel.append(ow);
    }

    // Authentic 2x-scaled Mojang 1.20.1 inventory.png (176x166 -> 352x332)
    const invBox = document.createElement('div');
    invBox.className = 'mc-mojang-inv';

    const doll = document.createElement('div');
    doll.className = 'mc-mojang-doll';
    const av = document.createElement('img');
    av.src = myProfile.avatar;
    av.alt = `${agentId} · ${myProfile.skinName}`;
    av.style.borderColor = myProfile.color;
    const nameEl = document.createElement('strong');
    nameEl.className = 'mc-doll-name';
    nameEl.textContent = `${agentId} · ${myProfile.skinName}`;
    nameEl.style.color = myProfile.color;
    const stText = document.createElement('span');
    stText.textContent = `HP ${hud.health ?? '?'} · ${hud.dimension || 'overworld'}`;
    doll.append(av, nameEl, stText);
    invBox.append(doll);

    const placeSlot = (item, slotNum, x, y, opts = {}) => {
      const node = makeSlotNode(item, slotNum, { cls: 'mc-mojang-slot', ...opts });
      node.style.left = x + 'px';
      node.style.top = y + 'px';
      invBox.append(node);
    };

    // Armor slots (5..8) at Mojang (8, 8/26/44/62) * 2
    const armorPos = [[5, 16], [6, 52], [7, 88], [8, 124]];
    for (const [s, y] of armorPos) placeSlot(bySlot[s], s, 16, y, { changed: chSet.has(s) });
    // Offhand slot (45) at Mojang (77, 62) * 2
    placeSlot(offhand, 45, 154, 124, { changed: chSet.has(45) });
    // 2x2 Crafting (1..4) at (98/116, 18/36) * 2 + output (0) at (154, 28) * 2
    placeSlot(bySlot[1], 1, 196, 36);
    placeSlot(bySlot[2], 2, 232, 36);
    placeSlot(bySlot[3], 3, 196, 72);
    placeSlot(bySlot[4], 4, 232, 72);
    placeSlot(bySlot[0], 0, 308, 56);
    // 3x9 Main Backpack (9..35) at (8 + col*18, 84 + row*18) * 2
    for (let r = 0; r < 3; r++) {
      for (let c = 0; c < 9; c++) {
        const s = 9 + r * 9 + c;
        placeSlot(bySlot[s], s, 16 + c * 36, 168 + r * 36, { changed: chSet.has(s) });
      }
    }
    // 9-slot Hotbar (36..44) at (8 + col*18, 142) * 2
    for (let c = 0; c < 9; c++) {
      const s = 36 + c;
      placeSlot(bySlot[s], s, 16 + c * 36, 284, { changed: chSet.has(s) });
    }

    panel.append(invBox);
  }

  function notifyParent() {
    if (window.parent && window.parent !== window) {
      try {
        window.parent.postMessage(
          { type: 'mc-viewer-state', agent: agentId, invOpen: state.invOpen, cameraMode: state.cameraMode },
          window.location.origin
        );
      } catch {}
    }
  }

  function toggleInv(force) {
    state.invOpen = typeof force === 'boolean' ? force : !state.invOpen;
    $('mc-inv-backdrop').hidden = !state.invOpen;
    $('v-btn-inv').classList.toggle('active', state.invOpen);
    lastHudSig = '';
    if (state.invOpen) renderHud();
    else hideTip();
    notifyParent();
  }

  $('mc-inv-backdrop').addEventListener('click', (ev) => {
    if (ev.target === $('mc-inv-backdrop')) toggleInv(false);
  });

  // Tier 1 HUD polling from /api/live-hud (auto-yields if Tier 2 live socket hud arrives)
  async function pollTier1Hud() {
    if (!state.tier2Active && !state.paused) {
      try {
        const q = runId ? ('?run=' + encodeURIComponent(runId)) : '';
        const resp = await fetch('/api/live-hud' + q, { cache: 'no-store' });
        if (resp.ok) {
          const data = await resp.json();
          const mine = data && data.players && data.players[agentId];
          if (mine && mine.available && !state.tier2Active) {
            state.hud = mine;
            renderHud();
          }
        }
      } catch {}
    }
    setTimeout(pollTier1Hud, 3000);
  }
  pollTier1Hud();

  // Wire HUD / Inventory / Quality / Mode controls independently of WebGL
  let applyQualityFn = () => {
    const prof = QUALITY_PROFILES[state.quality] || QUALITY_PROFILES.fast;
    $('v-btn-qual').textContent = prof.label;
  };
  let applyCameraModeFn = (mode) => {
    state.cameraMode = mode === 'third' ? 'third' : 'first';
    const isThird = state.cameraMode === 'third';
    $('v-btn-cam').textContent = isThird ? 'F5: 第三视角(锁定)' : 'F5: 第一视角';
    $('v-btn-cam').classList.toggle('active', isThird);
    $('orbit-hint').hidden = !isThird || state.isThumb;
    notifyParent();
  };

  $('v-btn-cam').addEventListener('click', () => applyCameraModeFn(state.cameraMode === 'first' ? 'third' : 'first'));
  $('v-btn-qual').addEventListener('click', () => {
    const next = QUALITY_ORDER[(QUALITY_ORDER.indexOf(state.quality) + 1) % QUALITY_ORDER.length];
    state.quality = next;
    applyQualityFn();
  });
  $('v-btn-inv').addEventListener('click', () => toggleInv());
  $('v-btn-hud').addEventListener('click', () => {
    state.showHud = !state.showHud;
    document.body.classList.toggle('hide-hud', !state.showHud);
    $('v-btn-hud').classList.toggle('active', state.showHud);
  });

  window.addEventListener('keydown', (ev) => {
    if (ev.key === 'F5') { ev.preventDefault(); applyCameraModeFn(state.cameraMode === 'first' ? 'third' : 'first'); }
    else if (ev.key === 'e' || ev.key === 'E') { ev.preventDefault(); toggleInv(); }
    else if (ev.key === 'h' || ev.key === 'H') { $('v-btn-hud').click(); }
    else if (ev.key === 'Escape' && state.invOpen) { toggleInv(false); }
  });

  // Parent #live deck control channel (works even without WebGL!)
  window.addEventListener('message', (ev) => {
    if (ev.origin !== window.location.origin || !ev.data || ev.data.type !== 'mc-viewer-ctrl') return;
    const d = ev.data;
    if (typeof d.paused === 'boolean') {
      const wasPaused = state.paused;
      state.paused = d.paused;
      if (wasPaused && !state.paused) window.requestAnimationFrame(() => applyQualityFn());
    }
    if (typeof d.isThumb === 'boolean') {
      state.isThumb = d.isThumb;
      document.body.classList.toggle('is-thumb', state.isThumb);
      applyQualityFn();
    }
    if (d.cameraMode && d.cameraMode !== state.cameraMode) applyCameraModeFn(d.cameraMode);
    if (d.quality && QUALITY_PROFILES[d.quality] && d.quality !== state.quality) {
      state.quality = d.quality;
      applyQualityFn();
    }
    if (typeof d.showHud === 'boolean') {
      state.showHud = d.showHud;
      document.body.classList.toggle('hide-hud', !state.showHud);
      $('v-btn-hud').classList.toggle('active', state.showHud);
    }
    if (d.toggleInv === true) toggleInv();
    else if (typeof d.invOpen === 'boolean') toggleInv(d.invOpen);
  });

  // Main Three.js + Prismarine Viewer Bootstrap (called by patched index.js)
  window.__MC_VIEWER_BOOT__ = ({ THREE, TWEEN, Viewer, Entity, io, Vec3 }) => {
    let renderer = null;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: false, powerPreference: 'low-power' });
    } catch {
      try { renderer = new THREE.WebGLRenderer({ antialias: false }); } catch { renderer = null; }
    }
    if (!renderer) {
      $('v-stat').textContent = `${agentId} · HUD 模式 (无 WebGL)`;
      return;
    }
    $('viewer-root').appendChild(renderer.domElement);

    const viewer = new Viewer(renderer);
    let lastSkyDim = '';
    skyUpdater = (dimRaw) => {
      const dim = String(dimRaw || '').toLowerCase();
      if (!dim || dim === lastSkyDim) return;
      lastSkyDim = dim;
      viewer.scene.background = new THREE.Color(dim.includes('nether') ? 0x330808 : dim.includes('end') ? 0x0c0916 : 0x9ec9f5);
    };
    if (state.hud && state.hud.dimension) skyUpdater(state.hud.dimension);
    let controls = null;
    let botMesh = null;
    let latestPos = null;
    let latestYaw = 0;
    let latestPitch = 0;
    let lastOrbitTarget = null;
    const pendingEntities = new Map();
    const knownEntityUsernames = new Map();
    const skinTextureCache = new Map();

    function getSkinTexture(url) {
      if (!skinTextureCache.has(url)) {
        const tex = new THREE.TextureLoader().load(url);
        tex.magFilter = THREE.NearestFilter;
        tex.minFilter = THREE.NearestFilter;
        tex.flipY = false;
        tex.wrapS = THREE.RepeatWrapping;
        tex.wrapT = THREE.RepeatWrapping;
        skinTextureCache.set(url, tex);
      }
      return skinTextureCache.get(url);
    }

    function buildNameTagSprite(username, accentColor, height) {
      const canvas = document.createElement('canvas');
      canvas.width = 256;
      canvas.height = 64;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = 'rgba(14, 16, 22, 0.82)';
      ctx.fillRect(0, 0, 256, 64);
      ctx.strokeStyle = '#000000';
      ctx.lineWidth = 4;
      ctx.strokeRect(2, 2, 252, 60);
      ctx.fillStyle = accentColor || '#4d8ce8';
      ctx.fillRect(4, 4, 10, 56);
      ctx.font = 'bold 36px ui-monospace, "Cascadia Mono", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = '#000000';
      ctx.fillText(String(username), 136, 34);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(String(username), 134, 32);
      const tex = new THREE.CanvasTexture(canvas);
      tex.magFilter = THREE.NearestFilter;
      tex.minFilter = THREE.LinearFilter;
      tex.needsUpdate = true;
      const mat = new THREE.SpriteMaterial({ map: tex, transparent: true, depthTest: false });
      const sprite = new THREE.Sprite(mat);
      sprite.position.y = (height || 1.8) + 0.48;
      sprite.scale.set(1.5, 0.38, 1);
      sprite.renderOrder = 950;
      return sprite;
    }

    function applyPlayerSkinAndTag(rootObj, username, height = 1.8) {
      if (!rootObj || !username) return;
      rootObj.userData = rootObj.userData || {};
      if (rootObj.userData.mcSkinApplied === username) return;
      rootObj.userData.mcSkinApplied = username;
      const prof = playerProfile(username);
      const skinTex = getSkinTexture(prof.skin);
      for (const child of [...rootObj.children]) {
        if (child.isSprite) {
          if (child.material && child.material.map && child.material.map.dispose) child.material.map.dispose();
          if (child.material && child.material.dispose) child.material.dispose();
          rootObj.remove(child);
        } else if (child.isSkinnedMesh || child.isMesh) {
          // Match vanilla 1.8-block player height (prismarine geometry spans 2.0 blocks)
          if (child.scale) child.scale.y = (1 / 16) * 0.9;
          // Replace material outright to avoid async race with Entity.js default steve.png load
          child.material = new THREE.MeshLambertMaterial({
            map: skinTex,
            transparent: true,
            skinning: Boolean(child.isSkinnedMesh),
            alphaTest: 0.1,
          });
        }
      }
      rootObj.add(buildNameTagSprite(username, prof.color, height));
    }

    // First-person 3D held item quad attached to camera
    const handGroup = new THREE.Group();
    const texLoader = new THREE.TextureLoader();
    const handGeo = new THREE.PlaneGeometry(0.42, 0.42);
    const handMat = new THREE.MeshBasicMaterial({ transparent: true, side: THREE.DoubleSide, depthTest: false });
    const handMesh = new THREE.Mesh(handGeo, handMat);
    handMesh.renderOrder = 999;
    handMesh.visible = false;
    handGroup.position.set(0.36, -0.28, -0.62);
    handGroup.rotation.set(0.08, -0.32, 0.14);
    handGroup.add(handMesh);
    viewer.camera.add(handGroup);
    viewer.scene.add(viewer.camera);

    let currentHandName = null;
    heldItemUpdater = (itemName) => {
      if (itemName === currentHandName) return;
      currentHandName = itemName;
      if (!itemName) { handMesh.visible = false; return; }
      const cands = itemCandidates(itemName);
      let idx = 0;
      const tryLoad = () => {
        if (idx >= cands.length) { handMesh.visible = false; return; }
        texLoader.load(cands[idx], (tex) => {
          tex.magFilter = THREE.NearestFilter;
          tex.minFilter = THREE.NearestFilter;
          handMat.map = tex;
          handMat.needsUpdate = true;
          handMesh.visible = (state.cameraMode === 'first');
          state.swingAnim = 0.7;
        }, undefined, () => { idx += 1; tryLoad(); });
      };
      tryLoad();
    };

    function applyQuality() {
      const prof = QUALITY_PROFILES[state.quality] || QUALITY_PROFILES.fast;
      const ratio = state.isThumb ? Math.min(0.55, prof.ratio) : prof.ratio;
      renderer.setPixelRatio(ratio);
      renderer.setSize(window.innerWidth, window.innerHeight, false);
      viewer.camera.aspect = Math.max(0.1, window.innerWidth / Math.max(1, window.innerHeight));
      viewer.camera.far = prof.far;
      viewer.camera.updateProjectionMatrix();
      $('v-btn-qual').textContent = prof.label;
    }
    applyQuality();
    window.addEventListener('resize', applyQuality);

    function ensureBotMesh() {
      if (!botMesh) {
        botMesh = new Entity('1.16.4', 'player', viewer.scene).mesh;
        viewer.scene.add(botMesh);
      }
      applyPlayerSkinAndTag(botMesh, agentId, 1.8);
      return botMesh;
    }

    function applyCameraMode(mode) {
      TWEEN.removeAll();
      state.cameraMode = mode === 'third' ? 'third' : 'first';
      const isThird = state.cameraMode === 'third';
      $('v-btn-cam').textContent = isThird ? 'F5: 第三视角(锁定)' : 'F5: 第一视角';
      $('v-btn-cam').classList.toggle('active', isThird);
      $('orbit-hint').hidden = !isThird || state.isThumb;
      handMesh.visible = (!isThird && !!currentHandName);

      if (isThird) {
        if (!controls) {
          controls = new THREE.OrbitControls(viewer.camera, renderer.domElement);
          controls.enablePan = false;          // Strictly locked to agent — NO free-flying!
          controls.enableRotate = true;        // Free 360-degree orbit around agent
          controls.enableZoom = true;
          controls.enableDamping = true;
          controls.dampingFactor = 0.14;
          controls.minDistance = 2.5;
          controls.maxDistance = 14;
          controls.maxPolarAngle = Math.PI * 0.88;
        }
        const mesh = ensureBotMesh();
        mesh.visible = true;
        if (latestPos) {
          mesh.position.set(latestPos.x, latestPos.y, latestPos.z);
          mesh.rotation.y = latestYaw;
          const tx = latestPos.x, ty = latestPos.y + 1.35, tz = latestPos.z;
          controls.target.set(tx, ty, tz);
          // Place orbit camera behind the agent initially
          const dist = 5.5;
          viewer.camera.position.set(tx + Math.sin(latestYaw) * dist, ty + 2.2, tz + Math.cos(latestYaw) * dist);
          controls.update();
          lastOrbitTarget = { x: tx, y: ty, z: tz };
        }
      } else {
        if (controls) { controls.dispose(); controls = null; }
        lastOrbitTarget = null;
        if (botMesh) botMesh.visible = false;
        viewer.camera.rotation.order = 'ZYX';
        if (latestPos) viewer.setFirstPersonCamera(latestPos, latestYaw, latestPitch);
      }
      notifyParent();
    }
    applyQualityFn = applyQuality;
    applyCameraModeFn = applyCameraMode;
    applyQuality();
    applyCameraMode(state.cameraMode);

    // Same-origin Socket.io over WebSocket-first proxy (single SSH port 34100/34101!)
    const basePath = window.location.pathname.endsWith('/') ? window.location.pathname : (window.location.pathname + '/');
    const socket = io({
      path: basePath + 'socket.io',
      query: runId ? { run: runId } : {},
      transports: ['websocket', 'polling'],
      reconnectionDelay: 1000,
      reconnectionDelayMax: 4000,
    });

    socket.on('connect', () => {
      $('reconnect-overlay').hidden = true;
      $('v-stat').textContent = `${agentId} · WS 已连`;
    });
    socket.on('disconnect', () => {
      $('reconnect-overlay').hidden = false;
      $('v-stat').textContent = `${agentId} · 重连中`;
    });

    const FALLBACK_ENTITY_STYLES = {
      marker: { hidden: true },
      interaction: { hidden: true },
      text_display: { hidden: true },
      block_display: { hidden: true },
      item_display: { hidden: true },
      item: { color: 0xf5d442, opacity: 0.9 },
      end_crystal: { color: 0xd47aff, opacity: 0.85 },
      area_effect_cloud: { color: 0x9b30ff, opacity: 0.28 },
      tnt: { color: 0xd9483b, opacity: 0.92 },
      falling_block: { color: 0xb5a989, opacity: 0.9 },
      glow_squid: { color: 0x48e0d8, opacity: 0.85 },
      spectral_arrow: { color: 0xffe066, opacity: 0.9 },
    };
    function styleFallbackEntity(entObj, entName) {
      if (!entObj || (entObj.userData && entObj.userData.mcFallbackStyled)) return;
      const key = (entObj.userData && entObj.userData.mcFallbackEntity) || entName;
      if (!entObj.userData?.mcFallbackEntity && key !== 'item') return;
      const st = FALLBACK_ENTITY_STYLES[key];
      if (st) {
        if (st.hidden) {
          entObj.visible = false;
        } else if (entObj.material) {
          if (entObj.material.color) entObj.material.color.setHex(st.color);
          entObj.material.transparent = st.opacity < 1;
          entObj.material.opacity = st.opacity;
        }
      }
      entObj.userData = { ...(entObj.userData || {}), mcFallbackStyled: true };
    }

    socket.on('version', (version) => {
      // 1.20.3+ renamed grass->short_grass and added 55 tuff/copper blocks absent from 1.20.1.json;
      // use 1.21.1 name-keyed blockStates/textures (0 missing blocks) while decoding chunks with real server version.
      const assetVersion = /^1\.20\.[3-9]$/.test(String(version || '')) ? '1.21.1' : version;
      if (!viewer.setVersion(assetVersion)) return false;
      if (version && viewer.world && viewer.world.version !== version && Array.isArray(viewer.world.workers)) {
        for (const w of viewer.world.workers) {
          w.postMessage({ type: 'version', version });
        }
      }
      knownEntityUsernames.clear();
      // Listen to chunks & blockUpdates directly; coalesce noisy entity updates per rendered frame!
      socket.off('loadChunk');
      socket.off('unloadChunk');
      socket.off('blockUpdate');
      socket.off('entity');
      socket.off('primitive');
      socket.on('loadChunk', ({ x, z, chunk }) => viewer.addColumn(x, z, chunk));
      socket.on('unloadChunk', ({ x, z }) => viewer.removeColumn(x, z));
      socket.on('blockUpdate', ({ pos, stateId }) => viewer.setBlockStateId(Vec3 ? new Vec3(pos.x, pos.y, pos.z) : new THREE.Vector3(pos.x, pos.y, pos.z), stateId));
      socket.on('primitive', (p) => viewer.updatePrimitive(p));
      socket.on('entity', (e) => {
        if (e && e.id !== undefined) {
          if (e.delete) knownEntityUsernames.delete(e.id);
          else if (e.username) knownEntityUsernames.set(e.id, e.username);
          const prev = pendingEntities.get(e.id);
          pendingEntities.set(e.id, (prev && !e.delete) ? { ...prev, ...e } : e);
        }
      });
    });

    // Tier 2 real-time 250ms HUD/container packet (automatically upgrades from Tier 1 polling!)
    socket.on('hud', (payload) => {
      if (!payload || typeof payload !== 'object') return;
      state.tier2Active = true;
      state.hud = { ...(state.hud || {}), ...payload, available: true };
      renderHud();
    });

    socket.on('position', ({ pos, yaw, pitch }) => {
      if (!pos) return;
      latestPos = pos;
      if (typeof yaw === 'number') latestYaw = yaw;
      if (typeof pitch === 'number') latestPitch = pitch;

      if (state.cameraMode === 'first') {
        viewer.setFirstPersonCamera(pos, latestYaw, latestPitch);
      } else if (controls) {
        const mesh = ensureBotMesh();
        mesh.visible = true;
        new TWEEN.Tween(mesh.position).to({ x: pos.x, y: pos.y, z: pos.z }, 80).start();
        const da = (latestYaw - mesh.rotation.y) % (Math.PI * 2);
        const dy = ((2 * da) % (Math.PI * 2)) - da;
        new TWEEN.Tween(mesh.rotation).to({ y: mesh.rotation.y + dy }, 80).start();

        const tx = pos.x, ty = pos.y + 1.35, tz = pos.z;
        if (!lastOrbitTarget) {
          controls.target.set(tx, ty, tz);
          viewer.camera.position.set(tx + Math.sin(latestYaw) * 5.5, ty + 2.2, tz + Math.cos(latestYaw) * 5.5);
        } else {
          // Shift BOTH target and camera by agent delta so user's rotated orbit angle stays locked!
          const dx = tx - lastOrbitTarget.x;
          const dty = ty - lastOrbitTarget.y;
          const dz = tz - lastOrbitTarget.z;
          controls.target.x += dx; controls.target.y += dty; controls.target.z += dz;
          viewer.camera.position.x += dx; viewer.camera.position.y += dty; viewer.camera.position.z += dz;
        }
        lastOrbitTarget = { x: tx, y: ty, z: tz };
      }
    });

    // Frame-rate limited render loop (0 GPU when paused; 8 FPS thumbs; 24/30/60 FPS active!)
    let lastRenderAt = 0;
    function animate(now) {
      window.requestAnimationFrame(animate);
      if (state.paused) return;
      const prof = QUALITY_PROFILES[state.quality] || QUALITY_PROFILES.fast;
      const targetFps = state.isThumb ? 8 : prof.fps;
      const minMs = 1000 / targetFps;
      if (now - lastRenderAt < minMs) return;
      lastRenderAt = now;

      // Flush coalesced entity packets once per frame
      if (pendingEntities.size) {
        for (const ent of pendingEntities.values()) {
          viewer.updateEntity(ent);
          if (!ent.delete) {
            const uname = ent.username || knownEntityUsernames.get(ent.id);
            const entObj = viewer.entities && viewer.entities.entities && viewer.entities.entities[ent.id];
            if (uname && entObj) {
              applyPlayerSkinAndTag(entObj, uname, ent.height || 1.8);
            } else if (entObj) {
              styleFallbackEntity(entObj, ent.name);
            }
          }
        }
        pendingEntities.clear();
      }

      // First-person held item swing animation
      if (state.swingAnim > 0) {
        state.swingAnim = Math.max(0, state.swingAnim - 0.14);
        const s = Math.sin(state.swingAnim * Math.PI);
        handGroup.position.set(0.36 - s * 0.14, -0.28 + s * 0.08, -0.62 - s * 0.1);
        handGroup.rotation.set(0.08 - s * 0.65, -0.32 - s * 0.35, 0.14 + s * 0.4);
      }

      if (controls) controls.update();
      viewer.update();
      renderer.render(viewer.scene, viewer.camera);

      state.fpsCount += 1;
      if (now - state.fpsLastAt >= 1200) {
        state.fpsDisplay = Math.round((state.fpsCount * 1000) / (now - state.fpsLastAt));
        state.fpsCount = 0;
        state.fpsLastAt = now;
        const modeTag = state.cameraMode === 'third' ? '3P' : '1P';
        $('v-stat').textContent = `${agentId} · ${modeTag} · ${state.fpsDisplay}fps`;
      }
    }
    window.requestAnimationFrame(animate);
  };
})();
