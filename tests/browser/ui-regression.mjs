// 由 ego-browser nodejs 导入并传入当前管理标签的 page。模型写入场景串行运行。
// runVueRegression(page, 'http://127.0.0.1:18888') 使用 fixture_server.py，不管理进程、标签或会话。
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';

const MODEL_ORIGIN = 'http://127.0.0.1:18888';
const BUS = 'select[aria-label="当前 EtherCAT 总线"]';
const BRIDGE = 'section[aria-label="中瑞桥接"]';
const TABS = '[role="tablist"][aria-label="虚拟卡"]';
const NAV = [
  ['EtherCAT 拓扑', '#ethercat'], ['模块与通道', '#calibration'],
  ['实时波形与控制', '#control'], ['中瑞桥接', '#bridge'],
  ['通信与诊断', '#diagnostics'], ['系统设置', '#system'],
];
const wait = (page, predicate, arg) => page.waitForFunction(predicate, arg, { timeout: 8000 });
const click = (page, name) => page.click(`loc=role:button[name='${name}']`, { label: name });

async function readModel(page, origin) {
  assert.equal(new URL(origin).href, MODEL_ORIGIN + '/', '只允许本机 18888 隔离模型');
  assert.equal(new URL(await page.url()).origin, MODEL_ORIGIN, '当前标签必须已打开隔离模型');
  const response = await page.fetch(MODEL_ORIGIN + '/__test/state');
  assert.ok(response.ok, '隔离模型未就绪');
  assert.equal(new URL(response.url).origin, MODEL_ORIGIN);
  const model = JSON.parse(response.body);
  assert.equal(model.port, 18888);
  assert.equal(model.model, '隔离浏览器模型 · 内存配置 · 无实机');
  return model;
}

async function selectedBus(page) {
  await page.waitForSelector(BUS, { state: 'visible' });
  return page.evaluate(selector => document.querySelector(selector).value, BUS);
}

async function navigate(page, title, hash) {
  await click(page, title);
  await wait(page, ([label, target]) =>
    (location.hash || '#ethercat') === target &&
    document.querySelector('nav[aria-label="功能导航"] [aria-current="page"]')?.textContent.trim() === label,
  [title, hash]);
}

export async function navigationAndRefresh(page, origin = MODEL_ORIGIN) {
  const initial = await readModel(page, origin);
  const busId = await selectedBus(page);
  const { session, epoch, connection } = initial.buses[busId];
  for (const [title, hash] of NAV) await navigate(page, title, hash);
  await navigate(page, ...NAV[0]);
  await page.reload();
  await wait(page, () => document.querySelector('nav [aria-current="page"]')?.textContent.trim() === 'EtherCAT 拓扑' &&
    [...document.querySelectorAll('button')].some(b => b.textContent.trim() === '本页管理'));
  assert.equal(await selectedBus(page), busId);
  const bus = (await readModel(page, origin)).buses[busId];
  assert.deepEqual([bus.session, bus.epoch, bus.connection], [session, epoch, connection]);
  return { pages: NAV.map(([name]) => name), busId, session, epoch, connection };
}

// 标签文本是实际表单的直接文本，避免动态生成的 snapshot ref 或持久化模块 ID。
const field = (name, tag, index = 1) =>
  `xpath=(//section[@aria-label='中瑞桥接']//fieldset//label[normalize-space(text()[1])='${name}']/${tag})[${index}]`;
const select = (page, name, option) => page.selectOption(field(name, 'select'), option);

async function editorValues(page) {
  return page.evaluate(selector => {
    const controls = [...document.querySelectorAll(selector + ' fieldset label')];
    return Object.fromEntries(controls.filter(label => label.offsetWidth && label.lastElementChild?.matches('select,input'))
      .map(label => [label.firstChild.textContent.trim(), label.lastElementChild.value]));
  }, BRIDGE);
}

async function saveCards(page, origin, busId) {
  const lastSave = model => model.commands.filter(c => c.bus_id === busId && c.action === 'bridge_save').at(-1);
  const before = lastSave(await readModel(page, origin))?.id;
  await click(page, '保存卡配置');
  await wait(page, selector =>
    [...document.querySelectorAll(selector + ' [role="status"]')].some(el => el.textContent.trim() === '卡配置已保存'),
  BRIDGE);
  const model = await readModel(page, origin);
  const command = lastSave(model);
  assert.ok(command?.id && command.id !== before, '必须取得新的当前总线保存回执');
  const cards = model.buses[busId].cards;
  assert.deepEqual(cards.map(c => c.id), command.args.config.cards.map(c => c.id));
  return { cards, commandId: command.id };
}

async function selectCard(page, name) {
  // 名称均由此文件产生，仅含汉字、拉丁字母、数字、连字符和空白。
  const tab = `xpath=//*[@role='tablist' and @aria-label='虚拟卡']//*[@role='tab'][.//*[normalize-space(text())='${name}']]`;
  await page.click(tab, { label: '选中本轮虚拟卡' });
  assert.equal((await editorValues(page))['名称'], name);
}

async function deleteCards(page, origin, busId, names) {
  for (const name of names) {
    await selectCard(page, name);
    await click(page, '删除本卡');
  }
  return saveCards(page, origin, busId);
}

export async function mixedCardCycles(page, origin = MODEL_ORIGIN, rounds = 20) {
  assert.ok(Number.isSafeInteger(rounds) && rounds > 0);
  const model = await readModel(page, origin);
  await navigate(page, ...NAV[3]);
  const busId = await selectedBus(page);
  await wait(page, () => document.querySelector('button[aria-label="添加原版虚拟卡"]')?.disabled === false);
  assert.ok(await page.evaluate(selector => [...document.querySelectorAll(selector + ' button')]
    .find(b => b.textContent.trim() === '保存卡配置')?.disabled, BRIDGE), '开始前须处理当前页已有的卡草稿');
  const baseline = model.buses[busId].cards;
  const prefix = '回归 ' + randomUUID().slice(0, 8) + '-';
  const seenIds = new Set(baseline.map(c => c.id));
  const results = [];
  let names = [];
  try {
    for (let i = 1; i <= rounds; i++) {
      const name = prefix + i;
      names = [name, name + ' 副本'];
      await click(page, '添加原版虚拟卡');
      await page.fill(field('名称', 'input'), name);
      await select(page, 'AI0', { index: 1 + i % 8 });
      await select(page, 'AO1', { index: 1 + (i + 1) % 8 });
      await select(page, '权限', 'true');
      if (i % 2 === 0) await select(page, '源数据缺口', 'strict');
      const original = await editorValues(page);
      await click(page, '复制为只读卡');
      const copy = await editorValues(page);
      assert.equal(copy['名称'], names[1]);
      await select(page, '协议类型', 'extended');
      if (i % 4 === 0) {
        await select(page, '协议类型', 'legacy');
        await select(page, '协议类型', 'extended');
      }
      const typedChannel = i % 2 === 0 ? 'CNT1' : 'RTD2';
      await page.click(`xpath=//section[@aria-label='中瑞桥接']//label[contains(.,'/ ${typedChannel} /')]/input[@type='checkbox']`,
        { label: '选取扩展输入' });
      const saved = await saveCards(page, origin, busId);
      assert.equal(saved.cards.length, baseline.length + 2);
      assert.deepEqual(saved.cards.filter(c => !names.includes(c.name)), baseline);
      const [a, b] = names.map(n => saved.cards.find(card => card.name === n));
      for (const card of [a, b]) {
        assert.ok(card?.id && !seenIds.has(card.id), '每张卡都应获得独立且稳定的 ID');
        seenIds.add(card.id);
        assert.equal(card.bus_id, busId);
      }
      assert.deepEqual([a.port, b.port], [Number(original['TCP 端口']), Number(copy['TCP 端口'])]);
      assert.notEqual(a.port, b.port);
      assert.deepEqual([a.profile, b.profile], ['legacy', 'extended']);
      assert.deepEqual([a.ai.length, a.ao.length], [8, 2]);
      assert.deepEqual([a.ai[0], a.ao[0]], [original.AI0, original.AO1]);
      assert.deepEqual([b.ai, b.ao], [a.ai, a.ao]);
      assert.ok(a.ao_writable[0] && b.ao_writable.every(v => !v));
      assert.equal(a.source_gap_policy, i % 2 === 0 ? 'strict' : 'pause');
      assert.equal(b.typed.length, 1);
      assert.ok(b.typed[0].endsWith(':' + typedChannel));
      if (i % 5 === 0) {
        await page.reload();
        await wait(page, ({ selector, names }) => names.every(n =>
          [...document.querySelectorAll(selector + ' [role="tab"]')].some(t => t.offsetWidth && t.querySelector('strong')?.textContent === n)),
        { selector: TABS, names });
        assert.deepEqual((await readModel(page, origin)).buses[busId].cards, saved.cards);
      }
      const removed = await deleteCards(page, origin, busId, [...names].reverse());
      assert.deepEqual(removed.cards, baseline);
      await wait(page, ({ selector, names }) => [...document.querySelectorAll(selector + ' [role="tab"]')]
        .every(t => !names.includes(t.querySelector('strong')?.textContent)), { selector: TABS, names });
      results.push({ round: i, ids: [a.id, b.id], ports: [a.port, b.port], save: saved.commandId, remove: removed.commandId });
      names = [];
    }
  } catch (error) {
    try {
      const latest = (await readModel(page, origin)).buses[busId].cards;
      await click(page, '放弃卡草稿');
      const owned = latest.filter(c => names.includes(c.name)).map(c => c.name);
      if (owned.length) await deleteCards(page, origin, busId, owned);
      assert.deepEqual((await readModel(page, origin)).buses[busId].cards, baseline);
    } catch (cleanup) {
      throw new AggregateError([error, cleanup], '虚拟卡断言失败且模型配置恢复失败');
    }
    throw error;
  }
  return { busId, rounds, baselineCards: baseline.length, results };
}

export async function outputBoundsAndZero(page, origin = MODEL_ORIGIN) {
  const model = await readModel(page, origin);
  await navigate(page, ...NAV[2]);
  const busId = await selectedBus(page);
  const baseline = model.buses[busId];
  assert.equal(baseline.connection, 'OP');
  assert.ok(baseline.owners.length === 8 && baseline.owners.every(v => v === 'locked') && baseline.targets.every(v => v === 0),
    '按八路零值锁定的模型初态执行');
  const channel = await page.evaluate(() => [...document.querySelectorAll('article[data-channel]')]
    .find(e => e.offsetWidth && e.querySelector('input[aria-label$="目标电压或峰值"]'))?.dataset.channel);
  assert.ok(channel && /^[\w:-]+$/.test(channel), '请选择包含 AO 的模型模块');
  const card = `article[data-channel="${channel}"]`;
  const target = card + ' input[aria-label$="目标电压或峰值"]';
  const cardButton = name => `xpath=//article[@data-channel='${channel}']//button[normalize-space(.)='${name}']`;
  const apply = cardButton('应用');
  try {
    await page.click(cardButton('允许网页控制'), { label: '授权模型单通道' });
    await wait(page, s => document.querySelector(s)?.disabled === false, target);
    const armed = (await readModel(page, origin)).buses[busId];
    const index = armed.owners.indexOf('web');
    assert.ok(index >= 0 && armed.owners.filter(o => o === 'web').length === 1);
    await page.selectOption(card + ' select[aria-label$="波形"]', 'dc');
    assert.equal(await page.evaluate(s => document.querySelector(s).max, target), '10', '此场景使用电压输入');
    await page.fill(target, '0.5');
    await page.click(apply, { label: '应用模型目标电压' });
    await wait(page, s => document.querySelector(s + ' output')?.textContent.includes('0.500'), card);
    const accepted = (await readModel(page, origin)).buses[busId];
    assert.deepEqual(accepted.targets, baseline.targets.map((v, i) => i === index ? 0.5 : v));
    await page.fill(target, '12');
    assert.ok(await page.evaluate(s => document.querySelector(s).validity.rangeOverflow, target));
    await page.click(apply, { label: '验证越界目标被拦截' });
    const rejected = await readModel(page, origin);
    assert.deepEqual(rejected.buses[busId].targets, accepted.targets);
    assert.ok(!rejected.commands.some(c => c.bus_id === busId && c.action === 'set_output' &&
      c.args.channel_id === channel && c.args.voltage === 12 && !model.commands.some(old => old.id === c.id)));
  } finally {
    await readModel(page, origin);
    await click(page, '全部清零并锁定');
    await wait(page, s => document.querySelector(s)?.disabled, target);
    const cleared = (await readModel(page, origin)).buses[busId];
    assert.deepEqual(cleared.owners, baseline.owners);
    assert.deepEqual(cleared.targets, baseline.targets);
  }
  return { busId, channel, confirmedVoltage: 0.5, rejectedVoltage: 12, zeroLocked: true };
}

export async function runVueRegression(page, origin = MODEL_ORIGIN) {
  const navigation = await navigationAndRefresh(page, origin);
  const cards = await mixedCardCycles(page, origin);
  const output = await outputBoundsAndZero(page, origin);
  return { navigation, cards, output };
}

/*
旧脚本场景对照（组件或模型覆盖不计作本脚本浏览器实跑）：
- 参数跨页草稿、逐字段提交/重试、即时开关和两点预览过期：module-parameters.test.ts、viewer-contracts.test.ts。
- 模块与通道能力、五型号图片目录、类型化读数与无效值：module-topology.test.ts、test_module_catalog.py、test_typed_hardware.py。
- 卡数量及映射转换、重复写权限、切总线和后台冲突：bridge-page.test.ts；桥接停止后保护与重试语义另见 test_bridge.py。
- 故障片段、清空代次和在途数据：diagnostics-page.test.ts、diagnostics-model.test.ts、test_diagnostic_journal.py。
- 多总线并发、连接换代、权限和旧回执：viewer-contracts.test.ts、test_bus_manager.py。
- 弹层避让及焦点恢复、跨标签管理接管、逐个开关的点击区域、窄屏键盘滚动、故障片段网络重试与画布实例复用、
  拓扑核对提示、操作途中切总线和停止待确认的端到端页面表现，仍为单独浏览器场景；本入口不计这些场景通过。
*/
