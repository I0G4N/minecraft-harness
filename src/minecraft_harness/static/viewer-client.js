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
    dirt: '泥土', cobblestone: '圆石', stone: '石头', stone_bricks: '石砖', stone_brick_slab: '石砖台阶',
    stone_slab: '石头台阶', cobbled_deepslate: '深板岩圆石', deepslate: '深板岩', magma_block: '岩浆块',
    oak_planks: '橡木板', birch_planks: '白桦木板', spruce_planks: '云杉木板',
    oak_log: '橡木原木', birch_log: '白桦原木', oak_sapling: '橡树树苗', stick: '木棍',
    crafting_table: '工作台', furnace: '熔炉', chest: '箱子', torch: '火把', coal: '煤炭', charcoal: '木炭',
    iron_ingot: '铁锭', raw_iron: '粗铁', iron_nugget: '铁粒',
    gold_ingot: '金锭', raw_gold: '粗金', gold_nugget: '金粒',
    copper_ingot: '铜锭', raw_copper: '粗铜',
    diamond: '钻石', obsidian: '黑曜石', crying_obsidian: '哭泣的黑曜石', flint: '燧石',
    flint_and_steel: '打火石', fire_charge: '火焰弹',
    bucket: '铁桶', water_bucket: '水桶', lava_bucket: '岩浆桶', shield: '盾牌', bow: '弓', arrow: '箭',
    wooden_pickaxe: '木镐', wooden_sword: '木剑', wooden_axe: '木斧', wooden_shovel: '木锹',
    stone_pickaxe: '石镐', stone_sword: '石剑', stone_axe: '石斧', stone_shovel: '石锹',
    iron_pickaxe: '铁镐', iron_sword: '铁剑', iron_axe: '铁斧', iron_shovel: '铁锹',
    diamond_pickaxe: '钻石镐', diamond_sword: '钻石剑', diamond_axe: '钻石斧',
    iron_helmet: '铁头盔', iron_chestplate: '铁胸甲', iron_leggings: '铁护腿', iron_boots: '铁靴子',
    diamond_helmet: '钻石头盔', diamond_chestplate: '钻石胸甲', diamond_leggings: '钻石护腿', diamond_boots: '钻石靴子',
    ender_pearl: '末影珍珠', blaze_rod: '烈焰棒', blaze_powder: '烈焰粉', ender_eye: '末影之眼',
    end_crystal: '末影水晶', ghast_tear: '恶魂之泪', magma_cream: '岩浆膏', glowstone_dust: '萤石粉', quartz: '下界石英',
    apple: '苹果', golden_apple: '金苹果', bread: '面包', wheat: '小麦', wheat_seeds: '小麦种子',
    beef: '生牛肉', cooked_beef: '牛排', porkchop: '生猪排', cooked_porkchop: '熟猪排',
    mutton: '生羊肉', cooked_mutton: '熟羊肉', chicken: '生鸡肉', cooked_chicken: '熟鸡肉',
    rotten_flesh: '腐肉', bone: '骨头', string: '线', gunpowder: '火药', feather: '羽毛', leather: '皮革',
    white_wool: '白色羊毛', white_bed: '白色床', red_bed: '红色床',
    granite: '花岗岩', diorite: '闪长岩', andesite: '安山岩', gravel: '沙砾', sand: '沙子',
    netherrack: '下界岩', nether_bricks: '下界砖', soul_sand: '灵魂沙',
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

  // Full MC 1.20.4 item texture resolver (aliases + side/front/top + structural base fallback)
  const BLOCK_FIRST = new Set([
    'dirt', 'cobblestone', 'stone', 'oak_planks', 'birch_planks', 'spruce_planks', 'jungle_planks', 'acacia_planks',
    'dark_oak_planks', 'mangrove_planks', 'cherry_planks', 'crimson_planks', 'warped_planks', 'bamboo_planks',
    'oak_log', 'birch_log', 'spruce_log', 'jungle_log', 'acacia_log', 'dark_oak_log', 'mangrove_log', 'cherry_log',
    'crafting_table', 'furnace', 'obsidian', 'crying_obsidian', 'granite', 'diorite', 'andesite',
    'gravel', 'sand', 'red_sand', 'netherrack', 'nether_bricks', 'soul_sand', 'soul_soil', 'stone_bricks',
    'end_stone', 'torch', 'oak_sapling', 'hay_block', 'bookshelf', 'cobbled_deepslate', 'deepslate',
    'iron_ore', 'coal_ore', 'diamond_ore', 'copper_ore', 'gold_ore', 'deepslate_iron_ore', 'deepslate_coal_ore',
    'deepslate_diamond_ore', 'deepslate_copper_ore', 'deepslate_gold_ore', 'magma_block', 'grass_block',
    'tuff', 'blackstone', 'basalt', 'moss_block', 'clay', 'glowstone',
  ]);
  const ITEM_ALIASES = {
    shield: ['items/empty_armor_slot_shield.png'],
    furnace: ['blocks/furnace_front.png'],
    blast_furnace: ['blocks/blast_furnace_front.png'],
    smoker: ['blocks/smoker_front.png'],
    crafting_table: ['blocks/crafting_table_front.png'],
    chest: ['blocks/oak_planks.png'],
    trapped_chest: ['blocks/oak_planks.png'],
    ender_chest: ['blocks/obsidian.png'],
    magma_block: ['blocks/magma.png'],
    short_grass: ['blocks/grass.png'],
    tall_grass: ['blocks/tall_grass_top.png'],
    large_fern: ['blocks/large_fern_top.png'],
    moss_carpet: ['blocks/moss_block.png'],
    enchanted_golden_apple: ['items/golden_apple.png'],
    compass: ['items/compass_16.png'],
    recovery_compass: ['items/recovery_compass_16.png'],
    clock: ['items/clock_00.png'],
    crossbow: ['items/crossbow_standby.png'],
    grass_block: ['blocks/grass_block_side.png'],
    mycelium: ['blocks/mycelium_side.png'],
    podzol: ['blocks/podzol_side.png'],
    crimson_nylium: ['blocks/crimson_nylium_side.png'],
    warped_nylium: ['blocks/warped_nylium_side.png'],
    snow_block: ['blocks/snow.png'],
    snow: ['blocks/snow.png'],
    dirt_path: ['blocks/dirt_path_side.png'],
    farmland: ['blocks/farmland_moist.png'],
    cactus: ['blocks/cactus_side.png'],
    hay_block: ['blocks/hay_block_side.png'],
    bone_block: ['blocks/bone_block_side.png'],
    basalt: ['blocks/basalt_side.png'],
    polished_basalt: ['blocks/polished_basalt_side.png'],
    ancient_debris: ['blocks/ancient_debris_side.png'],
    quartz_block: ['blocks/quartz_block_side.png'],
    chiseled_quartz_block: ['blocks/chiseled_quartz_block.png'],
    quartz_pillar: ['blocks/quartz_pillar.png'],
    smooth_quartz: ['blocks/quartz_block_bottom.png'],
    dried_kelp_block: ['blocks/dried_kelp_side.png'],
    pumpkin: ['blocks/pumpkin_side.png'],
    carved_pumpkin: ['blocks/carved_pumpkin.png'],
    jack_o_lantern: ['blocks/jack_o_lantern.png'],
    melon: ['blocks/melon_side.png'],
    tnt: ['blocks/tnt_side.png'],
    barrel: ['blocks/barrel_side.png'],
    beehive: ['blocks/beehive_front.png'],
    bee_nest: ['blocks/bee_nest_front.png'],
    composter: ['blocks/composter_side.png'],
    lectern: ['blocks/lectern_front.png'],
    loom: ['blocks/loom_front.png'],
    cartography_table: ['blocks/cartography_table_side1.png'],
    fletching_table: ['blocks/fletching_table_front.png'],
    smithing_table: ['blocks/smithing_table_front.png'],
    stonecutter: ['blocks/stonecutter_side.png'],
    grindstone: ['blocks/grindstone_side.png'],
    anvil: ['blocks/anvil.png'],
    chipped_anvil: ['blocks/anvil.png'],
    damaged_anvil: ['blocks/anvil.png'],
    enchanting_table: ['blocks/enchanting_table_top.png'],
    respawn_anchor: ['blocks/respawn_anchor_side4.png'],
    lodestone: ['blocks/lodestone_side.png'],
    scaffolding: ['blocks/scaffolding_side.png'],
    jukebox: ['blocks/jukebox_top.png'],
    piston: ['blocks/piston_side.png'],
    sticky_piston: ['blocks/piston_top_sticky.png'],
    observer: ['blocks/observer_front.png'],
    dispenser: ['blocks/dispenser_front.png'],
    dropper: ['blocks/dropper_front.png'],
    daylight_detector: ['blocks/daylight_detector_top.png'],
    target: ['blocks/target_side.png'],
    command_block: ['blocks/command_block_front.png'],
    repeating_command_block: ['blocks/repeating_command_block_front.png'],
    chain_command_block: ['blocks/chain_command_block_front.png'],
    sculk_sensor: ['blocks/sculk_sensor_side.png'],
    calibrated_sculk_sensor: ['blocks/calibrated_sculk_sensor_amethyst.png'],
    sculk_catalyst: ['blocks/sculk_catalyst_side.png'],
    sculk_shrieker: ['blocks/sculk_shrieker_side.png'],
    reinforced_deepslate: ['blocks/reinforced_deepslate_side.png'],
    muddy_mangrove_roots: ['blocks/muddy_mangrove_roots_side.png'],
    mangrove_roots: ['blocks/mangrove_roots_side.png'],
    ochre_froglight: ['blocks/ochre_froglight_side.png'],
    verdant_froglight: ['blocks/verdant_froglight_side.png'],
    pearlescent_froglight: ['blocks/pearlescent_froglight_side.png'],
    decorated_pot: ['blocks/terracotta.png'],
    chiseled_bookshelf: ['blocks/chiseled_bookshelf_occupied.png'],
    sunflower: ['blocks/sunflower_front.png'],
    lilac: ['blocks/lilac_top.png'],
    rose_bush: ['blocks/rose_bush_top.png'],
    peony: ['blocks/peony_top.png'],
    pitcher_plant: ['blocks/pitcher_crop_top_stage_4.png'],
    small_dripleaf: ['blocks/small_dripleaf_top.png'],
    big_dripleaf: ['blocks/big_dripleaf_top.png'],
    azalea: ['blocks/azalea_top.png'],
    flowering_azalea: ['blocks/flowering_azalea_top.png'],
    pointed_dripstone: ['blocks/pointed_dripstone_up_tip.png'],
    end_portal_frame: ['blocks/end_portal_frame_top.png'],
    dragon_head: ['blocks/obsidian.png'],
    player_head: ['blocks/oak_planks.png'],
    zombie_head: ['blocks/moss_block.png'],
    creeper_head: ['blocks/moss_block.png'],
    skeleton_skull: ['blocks/bone_block_side.png'],
    wither_skeleton_skull: ['blocks/coal_block.png'],
    piglin_head: ['blocks/netherrack.png'],
    conduit: ['blocks/prismarine.png'],
    crimson_hyphae: ['blocks/crimson_stem.png'],
    stripped_crimson_hyphae: ['blocks/stripped_crimson_stem.png'],
    warped_hyphae: ['blocks/warped_stem.png'],
    stripped_warped_hyphae: ['blocks/stripped_warped_stem.png'],
    suspicious_sand: ['blocks/suspicious_sand_0.png'],
    suspicious_gravel: ['blocks/suspicious_gravel_0.png'],
    trial_spawner: ['blocks/spawner.png'],
    crafter: ['blocks/crafting_table_front.png'],
    debug_stick: ['items/stick.png'],
    tipped_arrow: ['items/tipped_arrow_head.png'],
    petrified_oak_slab: ['blocks/oak_planks.png'],
  };
  const WOOD_TYPES = new Set(['oak', 'spruce', 'birch', 'jungle', 'acacia', 'dark_oak', 'mangrove', 'cherry', 'crimson', 'warped', 'bamboo']);
  function deriveItemBases(name) {
    const out = [];
    const add = (x) => { if (x && !out.includes(x)) out.push(x); };
    let cur = name;
    for (const pre of ['waxed_', 'infested_', 'petrified_']) {
      if (cur.startsWith(pre)) { cur = cur.slice(pre.length); add(cur); }
    }
    if (cur.includes('copper')) {
      if (!cur.endsWith('_block') && /copper_(slab|stairs|grate|bulb|door|trapdoor)$/.test(cur)) {
        add(cur.replace(/_(slab|stairs|grate|bulb|door|trapdoor)$/, ''));
      }
      if (cur.startsWith('exposed_')) add('exposed_copper');
      else if (cur.startsWith('weathered_')) add('weathered_copper');
      else if (cur.startsWith('oxidized_')) add('oxidized_copper');
      else add('copper_block');
    }
    if (cur.endsWith('_bed')) { add(cur.replace(/_bed$/, '_wool')); add('red_wool'); }
    if (cur.endsWith('_banner')) add(cur.replace(/_banner$/, '_wool'));
    if (cur.endsWith('_carpet')) add(cur.replace(/_carpet$/, '_wool'));
    if (cur.endsWith('_stained_glass_pane')) add(cur.replace(/_pane$/, ''));
    if (cur === 'glass_pane') add('glass');
    if (cur.endsWith('_spawn_egg')) add('egg');
    if (cur.endsWith('_wood')) add(`${cur.slice(0, -5)}_log`);
    if (cur.endsWith('_hanging_sign')) {
      const w = cur.slice(0, -13);
      add(`${w}_sign`);
      add(`${w}_planks`);
    }
    const m = cur.match(/^(.+)_(slab|stairs|wall|fence|fence_gate|button|pressure_plate|trapdoor|door|sign)$/);
    if (m) {
      const stem = m[1];
      if (WOOD_TYPES.has(stem)) add(`${stem}_planks`);
      add(stem);
      add(`${stem}s`);
      add(`${stem}_block`);
      add(`${stem}_planks`);
      if (stem.startsWith('smooth_')) {
        const s2 = stem.slice(7);
        add(s2); add(`${s2}_top`); add(`${s2}_bottom`); add(`${s2}_block`);
      }
      if (stem.endsWith('_tile')) add(`${stem}s`);
      if (stem === 'light_weighted') add('gold_block');
      if (stem === 'heavy_weighted') add('iron_block');
    }
    if (cur.startsWith('smooth_')) {
      const s2 = cur.slice(7);
      add(s2); add(`${s2}_top`); add(`${s2}_bottom`); add(`${s2}_block`);
    }
    if (cur.endsWith('_sandstone')) add(`${cur}_top`);
    if (cur.startsWith('tuff') || cur.endsWith('_tuff')) add('tuff');
    if (cur.endsWith('_coral_block') || cur.endsWith('_coral') || cur.endsWith('_coral_fan')) {
      add(cur.replace(/^dead_/, ''));
    }
    return out;
  }
  function itemCandidates(name) {
    if (!name || name === 'air') return [];
    const cands = [];
    const push = (rel) => {
      const url = `/mc-textures/${rel}`;
      if (!cands.includes(url)) cands.push(url);
    };
    if (ITEM_ALIASES[name]) {
      for (const rel of ITEM_ALIASES[name]) push(rel);
    }
    if (BLOCK_FIRST.has(name)) {
      push(`blocks/${name}.png`);
      push(`blocks/${name}_front.png`);
      push(`blocks/${name}_side.png`);
      push(`blocks/${name}_top.png`);
      push(`items/${name}.png`);
    } else {
      push(`items/${name}.png`);
      push(`blocks/${name}.png`);
      push(`blocks/${name}_front.png`);
      push(`blocks/${name}_side.png`);
      push(`blocks/${name}_top.png`);
    }
    for (const b of deriveItemBases(name)) {
      push(`blocks/${b}.png`);
      push(`items/${b}.png`);
      push(`blocks/${b}_side.png`);
      push(`blocks/${b}_top.png`);
      push(`blocks/${b}_front.png`);
    }
    return cands;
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
  let hudDirty = false;
  let prevHealth = null;
  let hurtFlashTimer = null;

  function computeEnvTag(hud) {
    if (!hud || typeof hud.timeOfDay !== 'number') return '';
    const tod = ((hud.timeOfDay % 24000) + 24000) % 24000;
    let tag = (tod >= 13500 && tod < 22500) ? ' · 🌙'
      : ((tod >= 11500 && tod < 13500) || tod >= 22500 || tod < 1000) ? ' · 🌅'
        : ' · ☀';
    if (hud.isRaining) tag += '🌧';
    return tag;
  }

  function triggerHurtFlash() {
    const el = $('viewer-hurt-flash');
    if (!el || state.paused || document.hidden) return;
    el.classList.add('active');
    if (hurtFlashTimer) clearTimeout(hurtFlashTimer);
    hurtFlashTimer = setTimeout(() => {
      el.classList.remove('active');
      hurtFlashTimer = null;
    }, 180);
  }

  function renderHud() {
    const hud = state.hud;
    if (!hud) return;
    if (skyUpdater) skyUpdater(hud.dimension || 'overworld', hud.timeOfDay, hud.isRaining, hud.viewDistance);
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

    const envTag = computeEnvTag(hud);
    const sig = JSON.stringify([hud.health, hud.food, heldSlot, hud.xpLevel, hud.xpProgress, state.invOpen ? envTag : '', inv, hud.deltas, hud.openWindow, state.invOpen]);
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

    const ctxLimit = typeof hud.compaction_trigger_tokens === 'number' && hud.compaction_trigger_tokens > 0
      ? hud.compaction_trigger_tokens
      : 112000;
    const xpPct = typeof hud.xpProgress === 'number'
      ? Math.round(Math.max(0, Math.min(1, hud.xpProgress)) * 100)
      : (typeof hud.ctx_tokens === 'number' ? Math.min(100, Math.round((hud.ctx_tokens / ctxLimit) * 100)) : 0);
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
    title.textContent = `${agentId} · ${state.tier2Active ? '实时 4Hz 容器/背包流' : '实测槽位快照 #' + (hud.event_seq || '')}`;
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
    stText.textContent = `HP ${hud.health ?? '?'} · ${hud.dimension || 'overworld'}${computeEnvTag(hud)}`;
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

  function fitInvPanel() {
    const panel = $('mc-inv-panel');
    if (!panel) return;
    if (!state.invOpen) { panel.style.transform = ''; return; }
    const scale = Math.min(1, (window.innerWidth - 20) / 364, (window.innerHeight - 24) / 386);
    panel.style.transform = scale < 0.99 ? `scale(${Math.max(0.45, scale).toFixed(3)})` : '';
  }

  function toggleInv(force) {
    state.invOpen = typeof force === 'boolean' ? force : !state.invOpen;
    $('mc-inv-backdrop').hidden = !state.invOpen;
    document.body.classList.toggle('inv-open', state.invOpen);
    $('v-btn-inv').classList.toggle('active', state.invOpen);
    lastHudSig = '';
    if (state.invOpen) { renderHud(); fitInvPanel(); }
    else { fitInvPanel(); hideTip(); }
    notifyParent();
  }
  window.addEventListener('resize', () => { if (state.invOpen) fitInvPanel(); });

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
      if (wasPaused && !state.paused) {
        if (hudDirty) { hudDirty = false; renderHud(); }
        window.requestAnimationFrame(() => applyQualityFn());
      }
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
    let currentSkyDim = 'overworld';
    let currentSkyHex = 0x9ec9f5;
    let currentViewDistance = 2;
    let lastSkyKey = '';
    function blendHex(c1, c2, t) {
      const u = Math.max(0, Math.min(1, t));
      const r1 = (c1 >> 16) & 255, g1 = (c1 >> 8) & 255, b1 = c1 & 255;
      const r2 = (c2 >> 16) & 255, g2 = (c2 >> 8) & 255, b2 = c2 & 255;
      return (Math.round(r1 + (r2 - r1) * u) << 16) | (Math.round(g1 + (g2 - g1) * u) << 8) | Math.round(b1 + (b2 - b1) * u);
    }
    function applyFog() {
      const prof = QUALITY_PROFILES[state.quality] || QUALITY_PROFILES.fast;
      const vdBlocks = Math.max(2, Math.min(8, currentViewDistance)) * 16;
      const fogFar = currentSkyDim.includes('nether')
        ? Math.min(prof.far, vdBlocks, 52)
        : Math.min(prof.far, vdBlocks + 4);
      const fogNear = Math.max(10, Math.round(fogFar * 0.58));
      if (!viewer.scene.fog) {
        viewer.scene.fog = new THREE.Fog(currentSkyHex, fogNear, fogFar);
      } else {
        viewer.scene.fog.color.setHex(currentSkyHex);
        viewer.scene.fog.near = fogNear;
        viewer.scene.fog.far = fogFar;
      }
    }
    skyUpdater = (dimRaw, timeOfDay, isRaining, viewDistance) => {
      const dim = String(dimRaw || 'overworld').toLowerCase();
      if (Number.isInteger(viewDistance) && viewDistance >= 1 && viewDistance <= 8) {
        currentViewDistance = viewDistance;
      }
      const hasTod = typeof timeOfDay === 'number' && Number.isFinite(timeOfDay);
      const tod = hasTod ? (((Math.round(timeOfDay) % 24000) + 24000) % 24000) : null;
      const rain = Boolean(isRaining);
      const skyKey = `${dim}|${tod === null ? 'none' : Math.round(tod / 100)}|${rain ? 1 : 0}|${currentViewDistance}`;
      if (skyKey === lastSkyKey) return;
      lastSkyKey = skyKey;
      currentSkyDim = dim;

      let ambient = 1.0;
      let dir = 0.5;
      if (dim.includes('nether')) {
        currentSkyHex = 0x330808;
        ambient = 0.85;
        dir = 0.35;
      } else if (dim.includes('end')) {
        currentSkyHex = 0x0c0916;
        ambient = 0.78;
        dir = 0.30;
      } else if (tod === null) {
        currentSkyHex = 0x9ec9f5;
        ambient = 1.0;
        dir = 0.5;
      } else {
        const DAY_SKY = 0x9ec9f5, TWILIGHT_SKY = 0xd07a4a, NIGHT_SKY = 0x0b1026;
        let dayF = 1.0;
        if (tod >= 1000 && tod < 11500) {
          dayF = 1.0;
          currentSkyHex = DAY_SKY;
        } else if (tod >= 11500 && tod < 12500) {
          const t = (tod - 11500) / 1000;
          dayF = 1.0 - 0.5 * t;
          currentSkyHex = blendHex(DAY_SKY, TWILIGHT_SKY, t);
        } else if (tod >= 12500 && tod < 13500) {
          const t = (tod - 12500) / 1000;
          dayF = 0.5 * (1.0 - t);
          currentSkyHex = blendHex(TWILIGHT_SKY, NIGHT_SKY, t);
        } else if (tod >= 13500 && tod < 22500) {
          dayF = 0.0;
          currentSkyHex = NIGHT_SKY;
        } else if (tod >= 22500 && tod < 23500) {
          const t = (tod - 22500) / 1000;
          dayF = 0.5 * t;
          currentSkyHex = blendHex(NIGHT_SKY, TWILIGHT_SKY, t);
        } else {
          const t = tod >= 23500 ? (tod - 23500) / 1500 : (tod + 500) / 1500;
          dayF = 0.5 + 0.5 * t;
          currentSkyHex = blendHex(TWILIGHT_SKY, DAY_SKY, t);
        }
        if (rain) {
          currentSkyHex = blendHex(currentSkyHex, 0x4b5563, 0.55);
          dayF *= 0.72;
        }
        ambient = 0.40 + 0.60 * dayF;
        dir = 0.12 + 0.43 * dayF;
      }
      viewer.scene.background = new THREE.Color(currentSkyHex);
      if (viewer.ambientLight) viewer.ambientLight.intensity = ambient;
      if (viewer.directionalLight) viewer.directionalLight.intensity = dir;
      applyFog();
    };
    skyUpdater(state.hud?.dimension || 'overworld', state.hud?.timeOfDay, state.hud?.isRaining, state.hud?.viewDistance);
    let controls = null;
    let botMesh = null;
    let botPosTween = null;
    let botRotTween = null;
    let latestPos = null;
    let latestYaw = 0;
    let latestPitch = 0;
    let lastOrbitTarget = null;
    const pendingEntities = new Map();
    const knownEntityUsernames = new Map();
    const skinTextureCache = new Map();
    const itemTextureCache = new Map();
    const itemTexturePending = new Map();
    const animatedEntityObjs = new Set();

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
      applyFog();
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
      if (botPosTween) { botPosTween.stop(); botPosTween = null; }
      if (botRotTween) { botRotTween.stop(); botRotTween = null; }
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
      boat: { color: 0x9c7244, opacity: 0.92 },
      chest_boat: { color: 0x8b6238, opacity: 0.92 },
      goat: { color: 0xe8e2d5, opacity: 0.92 },
      frog: { color: 0x6ea64b, opacity: 0.92 },
      warden: { color: 0x0f3b4c, opacity: 0.95 },
      allay: { color: 0x56d8ff, opacity: 0.88 },
      axolotl: { color: 0xf59cc0, opacity: 0.92 },
      camel: { color: 0xd4a96a, opacity: 0.92 },
      trader_llama: { color: 0xc29e74, opacity: 0.92 },
      item_frame: { color: 0x8f6b43, opacity: 0.8 },
      glow_item_frame: { color: 0x7ae8d5, opacity: 0.85 },
      painting: { color: 0x785b3a, opacity: 0.85 },
      glow_squid: { color: 0x48e0d8, opacity: 0.85 },
      spectral_arrow: { color: 0xffe066, opacity: 0.9 },
    };
    function isTextureInUse(tex) {
      if (!tex) return false;
      for (const obj of animatedEntityObjs) {
        if (!obj || !obj.children) continue;
        for (const child of obj.children) {
          if (child.material && child.material.map === tex) return true;
        }
      }
      return false;
    }
    function loadCachedItemTexture(itemName, onReady) {
      if (itemTextureCache.has(itemName)) {
        const tex = itemTextureCache.get(itemName);
        if (tex) onReady(tex);
        return;
      }
      if (itemTexturePending.has(itemName)) {
        itemTexturePending.get(itemName).push(onReady);
        return;
      }
      const callbacks = [onReady];
      itemTexturePending.set(itemName, callbacks);
      const cands = itemCandidates(itemName);
      let idx = 0;
      const tryLoad = () => {
        if (idx >= cands.length) {
          itemTextureCache.set(itemName, null);
          itemTexturePending.delete(itemName);
          return;
        }
        texLoader.load(cands[idx], (tex) => {
          tex.magFilter = THREE.NearestFilter;
          tex.minFilter = THREE.NearestFilter;
          if (itemTextureCache.size >= 512) {
            for (const [k, oldTex] of itemTextureCache.entries()) {
              if (!oldTex || !isTextureInUse(oldTex)) {
                itemTextureCache.delete(k);
                if (oldTex && oldTex.dispose) oldTex.dispose();
                break;
              }
            }
          }
          itemTextureCache.set(itemName, tex);
          const pending = itemTexturePending.get(itemName) || [];
          itemTexturePending.delete(itemName);
          for (const cb of pending) {
            try { cb(tex); } catch {}
          }
        }, undefined, () => { idx += 1; tryLoad(); });
      };
      tryLoad();
    }
    function clearCustomDecor(entObj) {
      animatedEntityObjs.delete(entObj);
      if (!entObj || !entObj.children) return;
      for (const child of [...entObj.children]) {
        if (child.userData && child.userData.mcCustomDecor) {
          entObj.remove(child);
          if (child.geometry && child.geometry.dispose) child.geometry.dispose();
          if (child.material && child.material.dispose) child.material.dispose();
        }
      }
    }
    function disposeCustomEntity(entObj) {
      if (entObj && entObj.userData) entObj.userData.mcDisposed = true;
      clearCustomDecor(entObj);
    }
    function styleFallbackEntity(entObj, ent) {
      if (!entObj || !ent) return;
      entObj.userData = entObj.userData || {};
      entObj.userData.mcDisposed = false;
      const key = entObj.userData.mcFallbackEntity || ent.name;
      if (!entObj.userData.mcFallbackEntity && key !== 'item' && key !== 'end_crystal') return;

      if (key === 'item' && ent.droppedItem && entObj.userData.mcDroppedItem !== ent.droppedItem) {
        entObj.userData.mcDroppedItem = ent.droppedItem;
        if (!entObj.userData.mcFallbackStyled && entObj.material) {
          const st = FALLBACK_ENTITY_STYLES.item;
          if (entObj.material.color) entObj.material.color.setHex(st.color);
          entObj.material.transparent = st.opacity < 1;
          entObj.material.opacity = st.opacity;
          entObj.userData.mcFallbackStyled = true;
        }
        clearCustomDecor(entObj);
        loadCachedItemTexture(ent.droppedItem, (tex) => {
          if (entObj.userData.mcDisposed || !entObj.parent || entObj.userData.mcDroppedItem !== ent.droppedItem) return;
          if (entObj.material) {
            entObj.material.transparent = true;
            entObj.material.opacity = 0;
            entObj.material.depthWrite = false;
          }
          const sprMat = new THREE.SpriteMaterial({ map: tex, transparent: true });
          const sprite = new THREE.Sprite(sprMat);
          sprite.scale.set(0.45, 0.45, 1);
          sprite.position.y = 0.28;
          sprite.userData = { mcCustomDecor: true, mcKind: 'item', mcBaseY: 0.28, mcPhase: (Number(ent.id) || 0) * 0.7 };
          entObj.add(sprite);
          animatedEntityObjs.add(entObj);
        });
        return;
      }

      if (key === 'end_crystal' && !entObj.userData.mcCrystalBuilt) {
        entObj.userData.mcCrystalBuilt = true;
        entObj.userData.mcFallbackStyled = true;
        if (entObj.material) {
          entObj.material.transparent = true;
          entObj.material.opacity = 0;
          entObj.material.depthWrite = false;
        }
        const core = new THREE.Mesh(
          new THREE.OctahedronGeometry(0.42, 0),
          new THREE.MeshLambertMaterial({ color: 0xe05aff, emissive: 0x5c0c7a, transparent: true, opacity: 0.92 })
        );
        core.position.y = 0.9;
        core.userData = { mcCustomDecor: true, mcKind: 'crystal', mcBaseY: 0.9, mcPhase: (Number(ent.id) || 0) * 0.9 };
        const frame = new THREE.Mesh(
          new THREE.BoxGeometry(0.85, 0.85, 0.85),
          new THREE.MeshBasicMaterial({ color: 0xffffff, wireframe: true })
        );
        frame.position.y = 0.9;
        frame.userData = { mcCustomDecor: true, mcKind: 'crystalFrame', mcBaseY: 0.9, mcPhase: (Number(ent.id) || 0) * 0.9 };
        entObj.add(core, frame);
        animatedEntityObjs.add(entObj);
        return;
      }

      if (entObj.userData.mcFallbackStyled) return;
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
      entObj.userData.mcFallbackStyled = true;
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
      if (typeof payload.health === 'number') {
        if (prevHealth !== null && payload.health < prevHealth - 0.05) triggerHurtFlash();
        prevHealth = payload.health;
      }
      state.hud = { ...(state.hud || {}), ...payload, available: true };
      if (state.paused || document.hidden) {
        hudDirty = true;
        return;
      }
      hudDirty = false;
      renderHud();
    });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && !state.paused && hudDirty) {
        hudDirty = false;
        renderHud();
      }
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
        const targetY = pos.y - (state.hud?.isSneaking ? 0.12 : 0);
        if (botPosTween) botPosTween.stop();
        botPosTween = new TWEEN.Tween(mesh.position).to({ x: pos.x, y: targetY, z: pos.z }, 80).start();
        const da = (latestYaw - mesh.rotation.y) % (Math.PI * 2);
        const dy = ((2 * da) % (Math.PI * 2)) - da;
        if (botRotTween) botRotTween.stop();
        botRotTween = new TWEEN.Tween(mesh.rotation).to({ y: mesh.rotation.y + dy }, 80).start();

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
      if (state.paused || document.hidden) return;
      const prof = QUALITY_PROFILES[state.quality] || QUALITY_PROFILES.fast;
      const targetFps = state.isThumb ? 8 : prof.fps;
      const minMs = 1000 / targetFps;
      if (now - lastRenderAt < minMs) return;
      lastRenderAt = now;

      // Flush coalesced entity packets once per frame
      if (pendingEntities.size) {
        for (const ent of pendingEntities.values()) {
          if (ent.delete) {
            const doomed = viewer.entities && viewer.entities.entities && viewer.entities.entities[ent.id];
            if (doomed) disposeCustomEntity(doomed);
            viewer.updateEntity(ent);
          } else {
            viewer.updateEntity(ent);
            const uname = ent.username || knownEntityUsernames.get(ent.id);
            const entObj = viewer.entities && viewer.entities.entities && viewer.entities.entities[ent.id];
            if (uname && entObj) {
              applyPlayerSkinAndTag(entObj, uname, ent.height || 1.8);
            } else if (entObj) {
              styleFallbackEntity(entObj, ent);
            }
          }
        }
        pendingEntities.clear();
      }

      if (animatedEntityObjs.size) {
        const sec = now * 0.001;
        for (const obj of animatedEntityObjs) {
          for (const child of obj.children) {
            const ud = child.userData;
            if (!ud || !ud.mcCustomDecor) continue;
            if (ud.mcKind === 'item') {
              child.position.y = ud.mcBaseY + Math.sin(sec * 2.4 + ud.mcPhase) * 0.08;
            } else if (ud.mcKind === 'crystal') {
              child.position.y = ud.mcBaseY + Math.sin(sec * 2.0 + ud.mcPhase) * 0.14;
              child.rotation.y = sec * 1.4 + ud.mcPhase;
              child.rotation.x = sec * 0.7;
            } else if (ud.mcKind === 'crystalFrame') {
              child.position.y = ud.mcBaseY + Math.sin(sec * 2.0 + ud.mcPhase) * 0.14;
              child.rotation.y = -sec * 1.1 + ud.mcPhase;
              child.rotation.z = sec * 0.5;
            }
          }
        }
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
    notifyParent();
  };
})();
