import type { SopEdge, SopNode, SopNodeKind, SopPort, SopWorkbench } from './types';

export const NODE_W = 240;
export const HEADER = 36;
export const SCRIPT_H = 48;
export const PORT_ROW = 26;

export const SOP_FIELDS: { id: string; label: string }[] = [
  { id: '', label: '不单独记录' },
  { id: 'purchase_plan', label: '购车计划' },
  { id: 'budget', label: '预算' },
  { id: 'intended_model', label: '意向车型' },
  { id: 'trade_in', label: '旧车置换' },
  { id: 'payment_method', label: '付款方式' },
  { id: 'customer_region', label: '所在区域' },
  { id: 'wechat_intent', label: '微信意向' },
];

export const KIND_LABEL: Record<SopNodeKind, string> = {
  start: '开场',
  speak: '话术',
  branch: '分支',
  end: '结束',
};

export function outputAnchor(node: SopNode, portId: string) {
  const index = Math.max(0, node.outputs.findIndex(port => port.id === portId));
  return { x: node.x + NODE_W, y: node.y + HEADER + SCRIPT_H + index * PORT_ROW + PORT_ROW / 2 };
}

export function inputAnchor(node: SopNode) {
  return { x: node.x, y: node.y + HEADER / 2 };
}

export function wirePath(from: { x: number; y: number }, to: { x: number; y: number }) {
  const bend = Math.max(48, Math.abs(to.x - from.x) * 0.45);
  return `M ${from.x} ${from.y} C ${from.x + bend} ${from.y}, ${to.x - bend} ${to.y}, ${to.x} ${to.y}`;
}

export function nodeHeight(node: SopNode) {
  return HEADER + SCRIPT_H + Math.max(1, node.outputs.length) * PORT_ROW;
}

export function graphBounds(graph: SopWorkbench) {
  if (graph.nodes.length === 0) return { x: 0, y: 0, width: NODE_W, height: HEADER + SCRIPT_H };
  const minX = Math.min(...graph.nodes.map(node => node.x));
  const minY = Math.min(...graph.nodes.map(node => node.y));
  const maxX = Math.max(...graph.nodes.map(node => node.x + NODE_W));
  const maxY = Math.max(...graph.nodes.map(node => node.y + nodeHeight(node)));
  return { x: minX, y: minY, width: maxX - minX, height: maxY - minY };
}

/** 按依赖深度从左到右分层排布，供「整理布局」使用。 */
export function autoLayoutGraph(graph: SopWorkbench): SopWorkbench {
  const byId = new Map(graph.nodes.map(node => [node.id, node]));
  const depth = new Map<string, number>();
  const incoming = new Map(graph.nodes.map(node => [node.id, 0]));
  for (const edge of graph.edges) {
    if (byId.has(edge.target)) incoming.set(edge.target, (incoming.get(edge.target) ?? 0) + 1);
  }
  for (const node of graph.nodes) {
    if ((incoming.get(node.id) ?? 0) === 0) depth.set(node.id, 0);
  }
  for (let round = 0; round < graph.nodes.length + 1; round += 1) {
    let changed = false;
    for (const edge of graph.edges) {
      if (!byId.has(edge.source) || !byId.has(edge.target) || !depth.has(edge.source)) continue;
      const next = Math.min((depth.get(edge.source) ?? 0) + 1, graph.nodes.length);
      if (!depth.has(edge.target) || next > (depth.get(edge.target) ?? 0)) {
        depth.set(edge.target, next);
        changed = true;
      }
    }
    if (!changed) break;
  }
  graph.nodes.forEach((node, index) => {
    if (!depth.has(node.id)) depth.set(node.id, Math.min(index + 1, graph.nodes.length));
  });
  const columns = new Map<number, SopNode[]>();
  for (const node of graph.nodes) {
    const level = Math.min(depth.get(node.id) ?? 0, 6);
    columns.set(level, [...(columns.get(level) ?? []), node]);
  }
  const placed = new Map<string, { x: number; y: number }>();
  for (const [level, nodes] of [...columns.entries()].sort((a, b) => a[0] - b[0])) {
    let y = 48;
    for (const node of [...nodes].sort((a, b) => a.y - b.y)) {
      placed.set(node.id, { x: 48 + level * 300, y });
      y += nodeHeight(node) + 40;
    }
  }
  return {
    ...graph,
    nodes: graph.nodes.map(node => ({ ...node, ...(placed.get(node.id) ?? {}) })),
  };
}

export function newId() {
  const bytes = crypto.getRandomValues(new Uint8Array(6));
  return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
}

function node(id: string, kind: SopNodeKind, x: number, y: number, title: string, script: string, field: string, outputs: SopPort[]): SopNode {
  return { id, kind, x, y, title, script, field, outputs };
}

function edge(id: string, source: string, sourcePort: string, target: string): SopEdge {
  return { id, source, source_port: sourcePort, target };
}

export function createNode(kind: SopNodeKind, x: number, y: number): SopNode {
  const id = newId();
  if (kind === 'branch') {
    return node(id, kind, x, y, '客户分支', '', '', [
      { id: 'yes', label: '同意' },
      { id: 'no', label: '拒绝' },
    ]);
  }
  if (kind === 'end') return node(id, kind, x, y, '结束', '好的，那不打扰您了，祝您生活愉快，再见。', '', []);
  if (kind === 'start') {
    return node(id, kind, x, y, '开场', '欸，您好，我是店里的销售顾问。想问一下您最近有没有购车计划？', 'purchase_plan', [{ id: 'next', label: '下一步' }]);
  }
  return node(id, kind, x, y, '提问', '您这边方便再说一下具体情况吗？', '', [{ id: 'next', label: '下一步' }]);
}

export function defaultSopGraph(): SopWorkbench {
  return {
    nodes: [
      node('start', 'start', 40, 90, '开场问购车计划', '欸，打扰了先生/女士，我是资料里的经销商销售经理，现在厂家有优惠活动，这儿问一下您有购车计划吗先生/女士？', 'purchase_plan', [{ id: 'next', label: '下一步' }]),
      node('reply', 'branch', 360, 40, '客户回应', '按客户这句话分流。已经说过的信息不要再问。反问来电原因时不得编造留资；弱拒绝最多挽回一次。', '', [
        { id: 'ask', label: '反问来电原因' },
        { id: 'strong', label: '强拒绝' },
        { id: 'weak', label: '弱拒绝' },
        { id: 'fuzzy', label: '模糊意向' },
        { id: 'model', label: '已有意向车型' },
      ]),
      node('explain', 'speak', 720, 20, '解释来电', '只有线索确为线上留资时才可以说：应该是您之前关注过我们店，在网上留过电话，那您现在还有购车计划吗先生/女士？不确定时改为道歉，不要编造留资记录，再问一次有没有购车计划。', 'purchase_plan', [{ id: 'next', label: '下一步' }]),
      node('recover', 'speak', 720, 240, '弱拒绝挽回', '这次厂家的优惠活动力度挺大的，比如资料中的车型优惠和旧车置换补贴，您不考虑一下吗先生/女士？车型、金额以知识库为准，不得照搬示例数字。大多数情况仍应结束，只有客户开始松口才继续。', 'purchase_plan', [{ id: 'go', label: '继续了解' }, { id: 'stop', label: '结束' }]),
      node('end-stop', 'end', 1080, 240, '礼貌结束', '好的，那不打扰您了先生/女士，祝您生活愉快，再见。', '', []),
      node('ask-budget', 'speak', 40, 430, '问预算', '想问一下您预算大概多少？我来帮您按资料推荐一下。', 'budget', [{ id: 'next', label: '下一步' }]),
      node('ask-model', 'speak', 360, 430, '问意向车型', '现在我们店里的车都有优惠，力度挺大的，资料中的车型最高优惠、置换和分期补贴都在。您看您具体想看哪个车？我给您介绍一下。', 'intended_model', [{ id: 'next', label: '下一步' }, { id: 'wechat', label: '先加微信发资料' }]),
      node('known-model', 'speak', 720, 430, '介绍已有车型', '现在该车型全系都有优惠，最高优惠以资料为准；如果您有旧车置换的话还有厂家补贴，同品牌和其他品牌补贴都以资料为准。方便的话我稍后让同事加您微信，把具体优惠和落地价发给您。', 'intended_model', [{ id: 'next', label: '下一步' }, { id: 'bargain', label: '客户还价' }, { id: 'wechat', label: '加微信发资料' }]),
      node('bargain', 'speak', 1080, 430, '客户还价', '现在官方该车型最高优惠以资料为准，我们店里还有促销活动，方便的话我加一下您微信，把具体优惠和落地价发给您。', 'intended_model', [{ id: 'next', label: '下一步' }]),
      node('trade', 'speak', 360, 660, '问旧车置换', '您这边有旧车置换吗？有旧车置换的话现在还有厂家补贴，同品牌和其他品牌补贴都以资料为准。', 'trade_in', [{ id: 'next', label: '下一步' }]),
      node('pay', 'speak', 720, 660, '问全款或贷款', '您这边是打算全款还是贷款呢？贷款的话现在还有贴息或者免息的优惠，您想了解一下吗？具体以资料为准。', 'payment_method', [{ id: 'next', label: '下一步' }]),
      node('region', 'speak', 1080, 660, '问所在区域', '您是在哪个区啊先生/女士？那您要是过来看车的话，搜索资料中的导航关键词就行，我们就在资料中的门店地址，您看您什么时候方便过来看车？', 'customer_region', [{ id: 'next', label: '下一步' }]),
      node('wechat', 'speak', 720, 880, '问能否加微信', '加微信可以贯穿介绍车型到约到店，但不要频繁要求。合适时机：发具体优惠和落地价、发门店地址、或收尾。方便的话我稍后让同事加您微信，把优惠和地址发给您。本系统不能直接加微信或发资料，需转人工跟进或请客户到店。', 'wechat_intent', [{ id: 'next', label: '下一步' }]),
      node('end-close', 'end', 1080, 880, '收尾话术', '好的那今天先聊到这里，我稍后让同事加您微信，把优惠信息发给您参考，您有什么问题可以随时沟通，祝您生活愉快，再见。', '', []),
    ],
    edges: [
      edge('e-start', 'start', 'next', 'reply'),
      edge('e-ask', 'reply', 'ask', 'explain'),
      edge('e-strong', 'reply', 'strong', 'end-stop'),
      edge('e-weak', 'reply', 'weak', 'recover'),
      edge('e-fuzzy', 'reply', 'fuzzy', 'ask-budget'),
      edge('e-known', 'reply', 'model', 'known-model'),
      edge('e-explain', 'explain', 'next', 'start'),
      edge('e-go', 'recover', 'go', 'ask-budget'),
      edge('e-stop', 'recover', 'stop', 'end-stop'),
      edge('e-budget', 'ask-budget', 'next', 'ask-model'),
      edge('e-model', 'ask-model', 'next', 'trade'),
      edge('e-model-wx', 'ask-model', 'wechat', 'wechat'),
      edge('e-known-next', 'known-model', 'next', 'trade'),
      edge('e-known-bargain', 'known-model', 'bargain', 'bargain'),
      edge('e-known-wx', 'known-model', 'wechat', 'wechat'),
      edge('e-bargain', 'bargain', 'next', 'wechat'),
      edge('e-trade', 'trade', 'next', 'pay'),
      edge('e-pay', 'pay', 'next', 'region'),
      edge('e-region', 'region', 'next', 'wechat'),
      edge('e-wechat', 'wechat', 'next', 'end-close'),
    ],
  };
}
